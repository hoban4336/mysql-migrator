# MySQL 이관 기술 및 스크립트 목록

## 1) `python-mysql-replication` 기반 이관

MySQL Binary Log를 실시간으로 읽어 소스 DB 변경사항을 타겟 DB에 반영하는 방식입니다.  
초기 데이터 적재(스냅샷) 이후 증분 동기화를 이어갈 때 유용합니다.

## 2) GTID 기반 이관

GTID(Global Transaction ID)를 기준으로 트랜잭션 적용 위치를 관리하며 이관/복제를 수행하는 방식입니다.  
장애 복구나 재시작 시점 관리에 유리하며, 정확한 재개 지점을 추적하기 쉽습니다.

### GTID 기반 스크립트
- `migrator/migrator.py`

## 참고 자료
- [MySQL 복제 / GTID 개념 참고](https://mjs1995.tistory.com/289)
