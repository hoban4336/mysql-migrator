"""PII 마스킹 처리 모듈"""

import fnmatch
import json
import re

# 이메일 정규식
EMAIL_REGEX = re.compile(r'[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}')


def mask_full(value: str) -> str:
    """전체 마스킹: 모든 문자를 *로 대체"""
    if not value:
        return value
    return "*" * len(str(value))


def mask_partial(value: str, keep_start: int = 1, keep_end: int = 0) -> str:
    """부분 마스킹: keep_start/keep_end 만큼 원본 유지, 나머지 * 처리"""
    if not value:
        return value
    s = str(value)
    length = len(s)

    if keep_start + keep_end >= length:
        return s

    masked_len = length - keep_start - keep_end
    if keep_end == 0:
        return s[:keep_start] + "*" * masked_len
    return s[:keep_start] + "*" * masked_len + s[-keep_end:]


def mask_email(value: str, keep_start: int = 1, keep_end: int = 0) -> str:
    """이메일 마스킹: 로컬파트만 마스킹, 도메인 유지"""
    if not value or "@" not in str(value):
        return mask_partial(value, keep_start, keep_end)

    local, domain = str(value).rsplit("@", 1)
    masked_local = mask_partial(local, keep_start, keep_end)
    return f"{masked_local}@{domain}"


def is_excluded(value: str, rule: dict) -> bool:
    """마스킹 예외 값/패턴 체크"""
    exclude_values = rule.get("exclude_values", [])
    if str(value) in exclude_values:
        return True

    exclude_patterns = rule.get("exclude_patterns", [])
    for pattern in exclude_patterns:
        if fnmatch.fnmatch(str(value), pattern):
            return True

    return False


def apply_masking(value, column_name: str, rule: dict) -> str:
    """단일 값에 마스킹 규칙 적용"""
    if value is None:
        return None

    mask_type = rule.get("type", "false")

    if mask_type == "false":
        return value

    if is_excluded(value, rule):
        return value

    if mask_type == "full":
        return mask_full(value)

    if mask_type == "partial":
        keep_start = rule.get("keep_start", 1)
        keep_end = rule.get("keep_end", 0)

        # 이메일 컬럼은 도메인 유지 로직 적용
        if "email" in column_name.lower():
            return mask_email(value, keep_start, keep_end)

        return mask_partial(value, keep_start, keep_end)

    return value


def mask_json_emails(value, rule: dict):
    """JSON 문자열 내부의 이메일을 찾아서 마스킹"""
    if not value:
        return value

    # bytes → str 변환
    if isinstance(value, bytes):
        value = value.decode("utf-8", errors="replace")

    # dict → str 변환 (MySQL JSON 타입이 dict로 반환되는 경우)
    if isinstance(value, dict):
        value = json.dumps(value, ensure_ascii=False)

    if not isinstance(value, str):
        return value

    keep_start = rule.get("keep_start", 1)
    keep_end = rule.get("keep_end", 0)
    exclude_values = rule.get("exclude_values", [])
    exclude_patterns = rule.get("exclude_patterns", [])

    def replace_email(match):
        email = match.group(0)
        # 예외 체크
        if email in exclude_values:
            return email
        for pattern in exclude_patterns:
            if fnmatch.fnmatch(email, pattern):
                return email
        return mask_email(email, keep_start, keep_end)

    return EMAIL_REGEX.sub(replace_email, value)


def mask_row(row: dict, table: str, masking_rules: dict) -> dict:
    """한 row의 모든 컬럼에 마스킹 적용"""
    table_rules = masking_rules.get(table, {})
    if not table_rules:
        return row

    # 대소문자 무시 매칭을 위한 룩업 테이블
    row_key_lower = {k.lower(): k for k in row.keys()}

    masked = dict(row)
    for column, rule in table_rules.items():
        actual_key = row_key_lower.get(column.lower())
        if actual_key and actual_key in masked:
            masked[actual_key] = apply_masking(masked[actual_key], column, rule)

    # json_fields: JSON 내부 이메일 마스킹
    for column, rule in table_rules.items():
        actual_key = row_key_lower.get(column.lower())
        if rule.get("type") == "json_email" and actual_key and actual_key in masked:
            email_rule = rule.get("email_rule", {"keep_start": 1, "keep_end": 0})
            email_rule["exclude_values"] = rule.get("exclude_values", [])
            email_rule["exclude_patterns"] = rule.get("exclude_patterns", [])
            masked[actual_key] = mask_json_emails(masked[actual_key], email_rule)

    return masked
