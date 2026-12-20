import sqlite3

con = sqlite3.connect("file:data/tasks.db?mode=ro", uri=True)
cur = con.cursor()
try:
    cur.execute("select key, value, updated_at from scheduler_state order by key")
    for row in cur.fetchall():
        print(row)
except Exception as e:
    print("ERR", e)
con.close()
