"""Целостность внешних ключей.

Баг: sql.js в export() переоткрывает соединение, и PRAGMA foreign_keys сбрасывается в OFF.
После первого сохранения удаление категории переставало каскадно удалять её лимиты,
а при наступлении нового месяца копирование лимитов падало с
«FOREIGN KEY constraint failed» — приложение не запускалось.
"""
import datetime, http.server, socketserver, threading, pathlib, functools, sys
from playwright.sync_api import sync_playwright

SITE = pathlib.Path(__file__).resolve().parent.parent / "docs"
H = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(SITE)); H.log_message = lambda *a: None
srv = socketserver.TCPServer(("127.0.0.1", 0), H); port = srv.server_address[1]
threading.Thread(target=srv.serve_forever, daemon=True).start()
base = f"http://localhost:{port}/"
fails = []
def check(name, ok, info=""):
    print(("OK  " if ok else "FAIL"), name, info); ok or fails.append(name)

# Общие помощники внутри страницы: память вместо IndexedDB и загрузка sql.js
HELPERS = """() => {
window.__mem = (bytes) => ({ bytes, load: async function () { return this.bytes; }, save: async function (b) { this.bytes = b; } });
window.__sql = () => initSqlJs({ locateFile: (f) => './vendor/' + f });
}"""

with sync_playwright() as p:
    b = p.chromium.launch()
    ctx = b.new_context(viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True)
    pg = ctx.new_page()
    errs = []
    pg.on("pageerror", lambda e: errs.append(str(e)))
    pg.goto(base + "?web"); pg.wait_for_selector(".onb-body")
    pg.evaluate(HELPERS)

    # 1. Причина: после сохранения (export) внешние ключи должны остаться включены
    r = pg.evaluate("""async () => {
      const SQL = await __sql();
      const db = await new Infra.SqliteDatabase(SQL, __mem(null)).open();
      db.run("INSERT INTO categories(id, name, color) VALUES (10, 'Кафе', '#000')");
      db.run("INSERT INTO budgets(period, total) VALUES ('2026-11', 1000)");
      db.run("INSERT INTO category_limits(period, category_id, amount) VALUES ('2026-11', 10, 100)");
      await db.flush();
      const fk = db.value('PRAGMA foreign_keys');
      const bytes = db.exportBytes();
      const fkAfterExport = db.value('PRAGMA foreign_keys');
      db.write(() => db.run('DELETE FROM categories WHERE id = 10'));
      return { fk, fkAfterExport, orphans: db.value('SELECT COUNT(*) FROM category_limits WHERE category_id = 10') };
    }""")
    check("внешние ключи включены после сохранения", r["fk"] == 1, str(r))
    check("внешние ключи включены после экспорта копии", r["fkAfterExport"] == 1, str(r))
    check("удаление категории удаляет её лимиты", r["orphans"] == 0, str(r))

    # 2. Починка базы, испорченной старой версией
    r = pg.evaluate("""async () => {
      const SQL = await __sql();
      const good = await new Infra.SqliteDatabase(SQL, __mem(null)).open();
      good.db.exec(`PRAGMA foreign_keys = OFF;
        INSERT INTO categories(id, name, color) VALUES (1, 'Еда', '#111');
        INSERT INTO budgets(period, total) VALUES ('2026-11', 5000);
        INSERT INTO category_limits(period, category_id, amount) VALUES ('2026-11', 1, 300), ('2026-11', 77, 200);
        INSERT INTO expenses(id, category_id, amount, spent_at) VALUES (1, 1, 50, '2026-11-10 12:00'), (2, 88, 70, '2026-11-11 12:00');
        INSERT INTO incomes(id, type_id, amount, received_at) VALUES (1, 99, 900, '2026-11-12 09:00');
        INSERT INTO income_plans(type_id, amount, day) VALUES (99, 900, 10);`);
      const bytes = good.db.export();
      const db = await new Infra.SqliteDatabase(SQL, __mem(bytes)).open();
      const check = db.all('PRAGMA foreign_key_check');
      const exp2 = db.get('SELECT e.amount, c.name, c.archived FROM expenses e JOIN categories c ON c.id = e.category_id WHERE e.id = 2');
      const inc1 = db.get('SELECT i.amount, t.name, t.archived FROM incomes i JOIN income_types t ON t.id = i.type_id WHERE i.id = 1');
      let copyErr = null;
      try { db.write(() => new Infra.BudgetRepository(db).copy('2026-11', '2026-12')); } catch (e) { copyErr = e.message; }
      return { check: check.length, exp2, inc1, copyErr,
        limits: db.all("SELECT category_id, amount FROM category_limits WHERE period = '2026-12'"),
        plans: db.value('SELECT COUNT(*) FROM income_plans'),
        persisted: !!db.store.bytes };
    }""")
    check("после открытия нарушений внешних ключей нет", r["check"] == 0, str(r))
    check("трата без категории сохранена в архивной «Удалённая категория»",
          r["exp2"] == {"amount": 70, "name": "Удалённая категория", "archived": 1}, str(r["exp2"]))
    check("зачисление без типа сохранено в архивном «Удалённый тип»",
          r["inc1"] == {"amount": 900, "name": "Удалённый тип", "archived": 1}, str(r["inc1"]))
    check("лимит удалённой категории убран, живой остался", r["limits"] == [{"category_id": 1, "amount": 300}], str(r["limits"]))
    check("ожидание по удалённому типу убрано", r["plans"] == 0, str(r["plans"]))
    check("копирование лимитов в новый месяц не падает", r["copyErr"] is None, str(r["copyErr"]))

    # 3. Запуск приложения в первый день нового периода с испорченной базой (как у пользователя)
    pg.evaluate("""async () => {
      const SQL = await __sql();
      const d = await new Infra.SqliteDatabase(SQL, __mem(null)).open();
      d.db.exec(`INSERT INTO settings(key, value) VALUES ('onboarded', '1'), ('start_day', '6'), ('currency', 'PLN');
        INSERT INTO categories(id, name, color, is_mandatory, due_day, is_savings) VALUES (1, 'Накопления', '#0F766E', 1, 15, 1), (2, 'Еда', '#111', 0, NULL, 0);
        INSERT INTO budgets(period, total) VALUES ('2026-11', 400000);
        INSERT INTO category_limits(period, category_id, amount) VALUES ('2026-11', 1, 50000), ('2026-11', 2, 100000);
        INSERT INTO expenses(category_id, amount, spent_at) VALUES (2, 4500, '2026-11-20 13:00');
        PRAGMA foreign_keys = OFF;
        INSERT INTO category_limits(period, category_id, amount) VALUES ('2026-11', 5, 20000);`);
      await new Infra.DeviceFileStore('budget-app').save(d.db.export());
    }""")
    pg.clock.set_fixed_time(datetime.datetime(2026, 12, 6, 23, 26))
    pg.reload(); pg.wait_for_selector(".hero, .boot .err", timeout=15000)
    err = pg.locator(".boot .err").count()
    check("приложение запускается 6 декабря с испорченной базой", err == 0,
          pg.inner_text(".boot") if err else pg.inner_text(".hero-big"))
    if not err:
        pg.wait_for_timeout(800)
        saved = pg.evaluate("""async () => {
          const bytes = await new Infra.DeviceFileStore('budget-app').load();
          const SQL = await __sql(); const d = new SQL.Database(bytes);
          return { fk: d.exec('PRAGMA foreign_key_check').length, limits: d.exec("SELECT COUNT(*) FROM category_limits WHERE period = '2026-12'")[0].values[0][0] };
        }""") if pg.evaluate("typeof __sql") == "function" else None
        if saved is None:
            pg.evaluate(HELPERS)
            saved = pg.evaluate("""async () => {
              const bytes = await new Infra.DeviceFileStore('budget-app').load();
              const SQL = await __sql(); const d = new SQL.Database(bytes);
              return { fk: d.exec('PRAGMA foreign_key_check').length, limits: d.exec("SELECT COUNT(*) FROM category_limits WHERE period = '2026-12'")[0].values[0][0] };
            }""")
        check("починенная база сохранена на устройстве", saved == {"fk": 0, "limits": 2}, str(saved))

    # 4. Плашка «Доступна новая версия» не пропадает, если запуск базы упал
    kept = pg.evaluate("""() => {
      const bar = document.createElement('div'); bar.id = 'update-bar'; document.getElementById('device').appendChild(bar);
      BudgetUI.showBootError(new Error('тест'));
      return !!document.getElementById('update-bar') && !!document.querySelector('.boot .err');
    }""")
    check("плашка обновления остаётся на экране ошибки", kept)
    b.close()
srv.shutdown()
print("errors:", errs or "none")
sys.exit(1 if fails else 0)
