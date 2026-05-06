"""MySQL PII Masking Migrator - GTID 기반 증분 이관"""

import json
import logging
import re
import signal
import sys
import time
from datetime import datetime
from pathlib import Path

import pymysql
import yaml
from pymysqlreplication import BinLogStreamReader
from pymysqlreplication.row_event import (
    DeleteRowsEvent,
    UpdateRowsEvent,
    WriteRowsEvent,
)

from masking import mask_row

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger(__name__)

CONFIG_PATH = Path("/app/config/config.yaml")
CHECKPOINT_PATH = Path("/app/config/checkpoint.json")

shutdown_requested = False


def signal_handler(signum, frame):
    global shutdown_requested
    logger.info("종료 시그널 수신, 현재 배치 완료 후 종료합니다...")
    shutdown_requested = True


signal.signal(signal.SIGTERM, signal_handler)
signal.signal(signal.SIGINT, signal_handler)


def load_config() -> dict:
    with open(CONFIG_PATH) as f:
        return yaml.safe_load(f)


def load_checkpoint() -> dict:
    if CHECKPOINT_PATH.exists():
        with open(CHECKPOINT_PATH) as f:
            return json.load(f)
    return {"gtid_set": "", "last_run": "", "status": "initialized"}


def save_checkpoint(gtid_set: str, status: str = "completed"):
    data = {
        "gtid_set": gtid_set,
        "last_run": datetime.now().isoformat(),
        "status": status,
    }
    with open(CHECKPOINT_PATH, "w") as f:
        json.dump(data, f, indent=2)
    logger.info(f"Checkpoint 저장: GTID={gtid_set}")


def get_target_connection(config: dict) -> pymysql.Connection:
    target = config["target"]
    return pymysql.connect(
        host=target["host"],
        port=target["port"],
        user=target["user"],
        password=target["password"],
        database=config["database"],
        charset="utf8mb4",
        collation="utf8mb4_0900_ai_ci",
        autocommit=False,
    )


def _effective_include_tables(config: dict) -> list[str]:
    """config.include_tables 가 비어 있으면 masking_rules 의 키(테이블명)만 대상. include_tables 를 넣으면 그 목록이 우선."""
    include = list(config.get("include_tables") or [])
    rules = config.get("masking_rules")
    if not isinstance(rules, dict):
        rules = {}
    if not include and len(rules) > 0:
        return list(rules.keys())
    return include


def get_target_tables(config: dict) -> set:
    """이관 대상 테이블 목록 결정: include가 있으면 그것만, 없으면 전체-exclude"""
    include = _effective_include_tables(config)
    if include:
        return set(include)
    exclude = set(config.get("exclude_tables", []))
    return None  # None이면 전체 대상 (exclude만 적용)


def is_target_table(table: str, config: dict) -> bool:
    """해당 테이블이 이관 대상인지 판단"""
    include = _effective_include_tables(config)
    if include:
        return table in include
    exclude = set(config.get("exclude_tables", []))
    return table not in exclude


def wait_for_databases(config: dict, max_retries: int = 30, interval: int = 5):
    """Source/Target DB가 준비될 때까지 대기"""
    for name, cfg in [("Source", config["source"]), ("Target", config["target"])]:
        for attempt in range(1, max_retries + 1):
            try:
                conn = pymysql.connect(
                    host=cfg["host"],
                    port=cfg["port"],
                    user=cfg["user"],
                    password=cfg["password"],
                    connect_timeout=5,
                )
                conn.close()
                logger.info(f"{name} DB 연결 성공")
                break
            except pymysql.err.OperationalError:
                logger.warning(
                    f"{name} DB 연결 대기 중... ({attempt}/{max_retries})"
                )
                time.sleep(interval)
        else:
            raise RuntimeError(f"{name} DB 연결 실패: {max_retries}회 시도 초과")


def _inject_create_if_not_exists(create_sql: str) -> str:
    """
    SHOW CREATE TABLE 결과에 IF NOT EXISTS 를 붙인다.

    - CREATE TEMPORARY TABLE 은 'CREATE TABLE' 문자열 치환으로는 잡히지 않음.
    - DDL 앞에 /*!50503 ... */ 등이 붙으면 ^create 로는 매칭되지 않음 → 본문 첫 CREATE 를 찾음.
    """
    s = create_sql.strip()
    if re.search(r"(?is)\bcreate\s+(temporary\s+)?table\s+if\s+not\s+exists\b", s):
        return create_sql
    s2 = re.sub(
        r"(?is)\bcreate\s+temporary\s+table\s+(?!if\s+not\s+exists\b)",
        "CREATE TEMPORARY TABLE IF NOT EXISTS ",
        s,
        count=1,
    )
    if s2 != s:
        return s2
    s3 = re.sub(
        r"(?is)\bcreate\s+table\s+(?!if\s+not\s+exists\b)",
        "CREATE TABLE IF NOT EXISTS ",
        s,
        count=1,
    )
    if s3 != s:
        return s3
    return create_sql.replace("CREATE TABLE", "CREATE TABLE IF NOT EXISTS", 1)


def _source_target_same_endpoint(config: dict) -> bool:
    """동일 인스턴스·동일 계정 인플레이스 마스킹 시 스키마 복제 불필요."""
    s, t = config.get("source") or {}, config.get("target") or {}

    def _host(h: object) -> str:
        return str(h or "").strip().lower()

    def _port(p: object) -> int:
        try:
            return int(p)
        except (TypeError, ValueError):
            return 3306

    return (
        _host(s.get("host")) == _host(t.get("host"))
        and _port(s.get("port")) == _port(t.get("port"))
        and str(s.get("user") or "") == str(t.get("user") or "")
        and str(s.get("password") or "") == str(t.get("password") or "")
    )


def ensure_target_schema(config: dict):
    """Source에서 테이블 구조를 가져와 Target에 생성 (없는 경우만)"""
    if _source_target_same_endpoint(config):
        logger.info(
            "Source 와 Target DB 엔드포인트가 동일합니다. "
            "ensure_target_schema 생략 (스키마는 이미 동일)."
        )
        return

    source_cfg = config["source"]

    source_conn = pymysql.connect(
        host=source_cfg["host"],
        port=source_cfg["port"],
        user=source_cfg["user"],
        password=source_cfg["password"],
        database=config["database"],
        charset="utf8mb4",
    )
    target_conn = get_target_connection(config)

    try:
        with source_conn.cursor() as cur:
            cur.execute("SHOW TABLES")
            tables = [row[0] for row in cur.fetchall()]

        for table in tables:
            if not is_target_table(table, config):
                continue

            with source_conn.cursor() as cur:
                cur.execute(f"SHOW CREATE TABLE `{table}`")
                create_sql = cur.fetchone()[1]

            create_sql = _inject_create_if_not_exists(create_sql)

            with target_conn.cursor() as cur:
                cur.execute(create_sql)
            target_conn.commit()
            logger.info(f"테이블 확인/생성: {table}")

    finally:
        source_conn.close()
        target_conn.close()


def get_column_names(config: dict) -> dict:
    """Source DB에서 테이블별 컬럼명 목록을 조회"""
    source_cfg = config["source"]
    conn = pymysql.connect(
        host=source_cfg["host"],
        port=source_cfg["port"],
        user=source_cfg["user"],
        password=source_cfg["password"],
        database=config["database"],
        charset="utf8mb4",
    )
    column_map = {}
    try:
        with conn.cursor() as cur:
            cur.execute("SHOW TABLES")
            tables = [row[0] for row in cur.fetchall()]
        for table in tables:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT COLUMN_NAME FROM INFORMATION_SCHEMA.COLUMNS "
                    "WHERE TABLE_SCHEMA=%s AND TABLE_NAME=%s "
                    "ORDER BY ORDINAL_POSITION",
                    (config["database"], table),
                )
                column_map[table] = [row[0] for row in cur.fetchall()]
    finally:
        conn.close()
    return column_map


def remap_row(row: dict, table: str, column_map: dict) -> dict:
    """UNKNOWN_COL 키를 실제 컬럼명으로 매핑"""
    columns = column_map.get(table)
    if not columns:
        return row

    # 키가 이미 정상이면 그대로 반환
    keys = list(row.keys())
    if keys and not keys[0].startswith("UNKNOWN_COL"):
        return row

    # UNKNOWN_COL0, UNKNOWN_COL1... → 실제 컬럼명 매핑
    values = list(row.values())
    if len(values) != len(columns):
        logger.warning(
            f"{table}: 컬럼 수 불일치 (binlog={len(values)}, schema={len(columns)})"
        )
        return row

    return dict(zip(columns, values))


def upsert_row(cursor, table: str, row: dict):
    """INSERT ON DUPLICATE KEY UPDATE - B서버 자체 데이터 보존"""
    columns = list(row.keys())
    placeholders = ", ".join(["%s"] * len(columns))
    col_names = ", ".join([f"`{c}`" for c in columns])
    update_clause = ", ".join([f"`{c}`=VALUES(`{c}`)" for c in columns])

    sql = (
        f"INSERT INTO `{table}` ({col_names}) VALUES ({placeholders}) "
        f"ON DUPLICATE KEY UPDATE {update_clause}"
    )
    cursor.execute(sql, list(row.values()))


def delete_row(cursor, table: str, row: dict):
    """DELETE 이벤트 처리"""
    pk_columns = [k for k in row.keys()]
    where_clause = " AND ".join([f"`{c}`=%s" for c in pk_columns[:1]])
    sql = f"DELETE FROM `{table}` WHERE {where_clause}"
    cursor.execute(sql, [list(row.values())[0]])


def initial_load(config: dict, column_map: dict):
    """초기 적재: Source에서 SELECT로 전체 데이터를 마스킹하여 Target에 UPSERT"""
    source_cfg = config["source"]
    masking_rules = config.get("masking_rules", {})
    batch_size = config.get("performance", {}).get("batch_size", 500)

    source_conn = pymysql.connect(
        host=source_cfg["host"],
        port=source_cfg["port"],
        user=source_cfg["user"],
        password=source_cfg["password"],
        database=config["database"],
        charset="utf8mb4",
        cursorclass=pymysql.cursors.SSDictCursor,
    )
    target_conn = get_target_connection(config)

    try:
        with source_conn.cursor() as src_cur:
            src_cur.execute("SHOW TABLES")
            tables = [list(row.values())[0] for row in src_cur]

        for table in tables:
            if not is_target_table(table, config):
                continue

            logger.info(f"초기 적재 시작: {table}")
            processed = 0

            with source_conn.cursor() as src_cur:
                src_cur.execute(f"SELECT * FROM `{table}`")

                batch = []
                for row in src_cur:
                    row = mask_row(row, table, masking_rules)
                    batch.append(row)

                    if len(batch) >= batch_size:
                        with target_conn.cursor() as tgt_cur:
                            for r in batch:
                                upsert_row(tgt_cur, table, r)
                        target_conn.commit()
                        processed += len(batch)
                        logger.info(f"  {table}: {processed}건 처리됨")
                        batch = []

                # 남은 배치 처리
                if batch:
                    with target_conn.cursor() as tgt_cur:
                        for r in batch:
                            upsert_row(tgt_cur, table, r)
                    target_conn.commit()
                    processed += len(batch)

            logger.info(f"초기 적재 완료: {table} → {processed}건")

        # 현재 GTID 위치 저장 (이후 증분은 여기부터)
        with source_conn.cursor() as cur:
            cur.execute("SELECT @@GLOBAL.gtid_executed AS gtid")
            result = next(cur)
            gtid_set = result["gtid"].replace("\n", "")

        save_checkpoint(gtid_set, "initial_load_completed")
        logger.info(f"초기 적재 완료, GTID 저장: {gtid_set}")

    finally:
        source_conn.close()
        target_conn.close()


def process_events(config: dict):
    """binlog 이벤트 읽기 → 마스킹 → Target UPSERT (증분)"""
    checkpoint = load_checkpoint()
    source_cfg = config["source"]
    masking_rules = config.get("masking_rules", {})
    batch_size = config.get("performance", {}).get("batch_size", 500)

    # 컬럼명 매핑 테이블 조회
    column_map = get_column_names(config)
    logger.info(f"컬럼 매핑 로드: {len(column_map)}개 테이블")

    # 초기 적재가 안 됐으면 먼저 수행
    if not checkpoint["gtid_set"]:
        logger.info("GTID 없음 → 초기 전체 적재 시작")
        initial_load(config, column_map)
        checkpoint = load_checkpoint()

    # GTID 기반 증분 스트림
    logger.info(f"GTID {checkpoint['gtid_set']} 이후 증분 처리 시작")
    stream_kwargs = {
        "connection_settings": {
            "host": source_cfg["host"],
            "port": source_cfg["port"],
            "user": source_cfg["user"],
            "passwd": source_cfg["password"],
        },
        "server_id": 99999,
        "blocking": False,
        "only_events": [WriteRowsEvent, UpdateRowsEvent, DeleteRowsEvent],
        "only_schemas": [config["database"]],
        "auto_position": checkpoint["gtid_set"],
    }

    stream = BinLogStreamReader(**stream_kwargs)
    target_conn = get_target_connection(config)

    processed = 0
    last_gtid = checkpoint["gtid_set"]

    try:
        for event in stream:
            if shutdown_requested:
                break

            table = event.table

            # 대상 테이블 필터링
            if not is_target_table(table, config):
                continue

            with target_conn.cursor() as cursor:
                for row_data in event.rows:
                    if isinstance(event, WriteRowsEvent):
                        row = remap_row(row_data["values"], table, column_map)
                        row = mask_row(row, table, masking_rules)
                        upsert_row(cursor, table, row)

                    elif isinstance(event, UpdateRowsEvent):
                        row = remap_row(row_data["after_values"], table, column_map)
                        row = mask_row(row, table, masking_rules)
                        upsert_row(cursor, table, row)

                    elif isinstance(event, DeleteRowsEvent):
                        row = remap_row(row_data["values"], table, column_map)
                        delete_row(cursor, table, row)

                    processed += 1

            # 배치 단위 커밋
            if processed % batch_size == 0 and processed > 0:
                target_conn.commit()
                logger.info(f"증분 배치 커밋: {processed}건 처리됨")

        # 최종 커밋
        target_conn.commit()

        # GTID 갱신
        source_conn = pymysql.connect(
            host=source_cfg["host"],
            port=source_cfg["port"],
            user=source_cfg["user"],
            password=source_cfg["password"],
            charset="utf8mb4",
        )
        try:
            with source_conn.cursor() as cur:
                cur.execute("SELECT @@GLOBAL.gtid_executed")
                last_gtid = cur.fetchone()[0].replace("\n", "")
        finally:
            source_conn.close()

        save_checkpoint(last_gtid, "completed")
        logger.info(f"증분 완료: {processed}건 처리")

    except Exception as e:
        target_conn.rollback()
        save_checkpoint(last_gtid, f"error: {str(e)}")
        logger.error(f"처리 중 오류: {e}")
        raise

    finally:
        stream.close()
        target_conn.close()


def run():
    logger.info("=" * 50)
    logger.info("MySQL PII Masking Migrator 시작")
    logger.info("=" * 50)

    config = load_config()

    # 테이블 필터 로깅 (대상 = masking_rules 키 또는 config 의 include_tables)
    eff_include = _effective_include_tables(config)
    exclude = list(config.get("exclude_tables") or [])
    if eff_include:
        logger.info(f"이관·마스킹 대상 테이블: {eff_include}")
    else:
        logger.info(f"이관 대상: exclude_tables 제외 전체 (exclude_tables={exclude})")

    # 마스킹 규칙 로깅
    for table, rules in config.get("masking_rules", {}).items():
        for col, rule in rules.items():
            mask_type = rule.get("type", "false")
            excludes = rule.get("exclude_values", [])
            logger.info(
                f"마스킹: {table}.{col} → {mask_type}"
                + (f" (예외: {excludes})" if excludes else "")
            )

    # DB 연결 대기 (Source/Target 모두 준비될 때까지)
    wait_for_databases(config)

    # Target 스키마 동기화
    logger.info("Target 스키마 동기화 중...")
    ensure_target_schema(config)

    # binlog 이벤트 처리
    logger.info("binlog 이벤트 처리 시작...")
    process_events(config)

    logger.info("Migrator 종료")


if __name__ == "__main__":
    run()
