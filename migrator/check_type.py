import pymysql
import yaml

config = yaml.safe_load(open("/app/config/config.yaml"))
src = config["source"]
conn = pymysql.connect(
    host=src["host"],
    port=src["port"],
    user=src["user"],
    password=src["password"],
    database=config["database"],
    charset="utf8mb4",
)
cur = conn.cursor()
cur.execute("SELECT contents FROM email_log LIMIT 1")
row = cur.fetchone()
print(f"type: {type(row[0])}")
print(f"repr: {repr(row[0][:200])}")
conn.close()
