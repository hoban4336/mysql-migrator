# MySQL 이관 기술 및 스크립트 목록

## 1) `python-mysql-replication` 기반 이관

MySQL Binary Log를 실시간으로 읽어 소스 DB 변경사항을 타겟 DB에 반영하는 방식입니다.  
초기 데이터 적재(스냅샷) 이후 증분 동기화를 이어갈 때 유용합니다.

### 주요 스크립트
- `migrator/migrator.py`: 이관 메인 실행 스크립트 (초기 적재 + 증분 반영 흐름)
- `migrator/masking.py`: PII 마스킹/변환 로직
- `migrator/check_masking.py`: 마스킹 결과 검증 유틸리티

## 2) GTID 기반 이관

GTID(Global Transaction ID)를 기준으로 트랜잭션 적용 위치를 관리하며 이관/복제를 수행하는 방식입니다.  
장애 복구나 재시작 시점 관리에 유리하며, 정확한 재개 지점을 추적하기 쉽습니다.

### GTID 기반 스크립트(예시 목록)
- `scripts/gtid_migrate.py`: GTID 기준 초기 이관 + 적용 시작점 설정
- `scripts/gtid_sync.py`: GTID 오프셋을 추적하며 증분 동기화 수행
- `scripts/gtid_resume.py`: 저장된 GTID 위치에서 동기화 재개
- `scripts/gtid_verify.py`: 소스/타겟 GTID 및 데이터 정합성 점검

> 위 GTID 스크립트는 운영 환경/요구사항에 맞춰 파일명과 역할을 조정해서 사용하세요.

## 참고 자료
- [MySQL 복제 / GTID 개념 참고](https://mjs1995.tistory.com/289)
