import pymysql
import yaml
from masking import mask_row

config = yaml.safe_load(open("/app/config/config.yaml"))
masking_rules = config.get("masking_rules", {})
src = config["source"]

print(f"masking_rules keys: {list(masking_rules.keys())}")
print(f"email_log rules: {masking_rules.get('email_log', 'NOT FOUND')}")

conn = pymysql.connect(
    host=src["host"],
    port=src["port"],
    user=src["user"],
    password=src["password"],
    database=config["database"],
    charset="utf8mb4",
    cursorclass=pymysql.cursors.DictCursor,
)
cur = conn.cursor()
cur.execute("SELECT * FROM email_log LIMIT 1")
row = cur.fetchone()

print(f"\ncolumns: {list(row.keys())}")
print(f"\ncontents before: {str(row.get('contents', ''))[:150]}")

masked = mask_row(row, "email_log", masking_rules)

print(f"\ncontents after:  {str(masked.get('contents', ''))[:150]}")
print(f"\nchanged: {row.get('contents') != masked.get('contents')}")
conn.close()
