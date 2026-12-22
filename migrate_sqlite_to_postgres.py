"""Copy the local SQLite database (instance/story.db) into the Postgres DB named by DATABASE_URL.

Usage (PowerShell):
    $env:DATABASE_URL = "postgresql://...neon.tech/neondb?sslmode=require"
    python migrate_sqlite_to_postgres.py --dry-run        # 무엇을 옮길지 확인만
    python migrate_sqlite_to_postgres.py                  # 실제 복사 (대상 DB가 비어 있어야 함)
    python migrate_sqlite_to_postgres.py --wipe           # 대상 DB의 기존 데이터를 지우고 복사
    Remove-Item Env:DATABASE_URL                          # 끝나면 환경변수 제거

Options:
    --sqlite PATH        원본 SQLite 경로 (기본: instance/story.db)
    --story-days N       스토리 만료일을 지금부터 N일 뒤로 연장 (기본: 3650, 0이면 연장 안 함)
"""

import argparse
import os
import sys
from datetime import timedelta

from sqlalchemy import create_engine, func, inspect, select, text


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--sqlite', default=os.path.join('instance', 'story.db'))
    parser.add_argument('--story-days', type=int, default=3650)
    parser.add_argument('--wipe', action='store_true')
    parser.add_argument('--dry-run', action='store_true')
    return parser.parse_args()


def main():
    args = parse_args()

    if not os.environ.get('DATABASE_URL'):
        sys.exit('DATABASE_URL 환경변수에 대상 Postgres 주소를 넣고 실행하세요.')
    if not os.path.exists(args.sqlite):
        sys.exit(f'SQLite 파일이 없습니다: {args.sqlite}')

    # create_app()이 DATABASE_URL을 읽어 대상 DB에 테이블을 만들고 호환 마이그레이션을 적용한다.
    from story import create_app, db
    from story.time_utils import kst_now_naive

    app = create_app()
    with app.app_context():
        target = db.engine
        source = create_engine('sqlite:///' + os.path.abspath(args.sqlite))
        source_tables = set(inspect(source).get_table_names())
        tables = [t for t in db.metadata.sorted_tables if t.name in source_tables]

        print(f'원본: {args.sqlite}')
        print(f'대상: {target.url.render_as_string(hide_password=True)}')

        # 1) 원본 읽기 (모델 타입으로 읽어서 날짜/불리언이 올바르게 변환되게 한다)
        data = {}
        with source.connect() as conn:
            for table in tables:
                src_cols = {c['name'] for c in inspect(source).get_columns(table.name)}
                cols = [c for c in table.columns if c.name in src_cols]
                data[table.name] = [dict(r._mapping) for r in conn.execute(select(*cols))]

        # 2) 원본에 남은 고아 행(지워진 부모를 가리키는 행) 정리: SQLite는 FK를 강제하지 않지만 Postgres는 거부한다.
        present = {}
        for table in tables:
            kept, dropped, nulled = [], 0, 0
            for row in data[table.name]:
                ok = True
                for fk in table.foreign_keys:
                    col = fk.parent.name
                    value = row.get(col)
                    if value is None:
                        continue
                    ref = present.get((fk.column.table.name, fk.column.name))
                    if ref is None:
                        ref = {r.get(fk.column.name) for r in data.get(fk.column.table.name, [])}
                    if value not in ref:
                        if fk.parent.nullable:
                            row[col] = None
                            nulled += 1
                        else:
                            ok = False
                            break
                if ok:
                    kept.append(row)
                else:
                    dropped += 1
            data[table.name] = kept
            for col in table.columns:
                present[(table.name, col.name)] = {r.get(col.name) for r in kept}
            note = ''
            if dropped or nulled:
                note = f'  (고아 행 제외 {dropped}개, 끊긴 참조 비움 {nulled}개)'
            print(f'  {table.name:<16} {len(kept):>5}행{note}')

        # 3) 스토리 만료 연장
        if args.story_days > 0 and 'story' in data:
            new_expiry = kst_now_naive() + timedelta(days=args.story_days)
            for row in data['story']:
                row['expires_at'] = new_expiry
            print(f'스토리 {len(data["story"])}개의 만료일을 {new_expiry:%Y-%m-%d}로 연장')

        if args.dry_run:
            print('--dry-run: 대상 DB는 변경하지 않았습니다.')
            return

        # 4) 대상 DB에 한 트랜잭션으로 쓰기
        with target.begin() as conn:
            existing = {t.name: conn.execute(select(func.count()).select_from(t)).scalar() for t in tables}
            non_empty = {k: v for k, v in existing.items() if v}
            if non_empty and not args.wipe:
                sys.exit(f'대상 DB에 이미 데이터가 있습니다: {non_empty}\n지우고 복사하려면 --wipe를 붙이세요.')
            if args.wipe:
                for table in reversed(tables):
                    conn.execute(table.delete())

            for table in tables:
                rows = data[table.name]
                if rows:
                    conn.execute(table.insert(), rows)

            # id를 직접 넣었으므로 Postgres 시퀀스를 최대값 뒤로 맞춘다 (안 하면 새 글 작성 시 id 충돌).
            if target.dialect.name == 'postgresql':
                for table in tables:
                    pk = list(table.primary_key.columns)
                    if len(pk) == 1 and pk[0].autoincrement in (True, 'auto') and pk[0].type.python_type is int:
                        name = pk[0].name
                        conn.execute(text(
                            f"SELECT setval(pg_get_serial_sequence('\"{table.name}\"', '{name}'), "
                            f"COALESCE((SELECT MAX(\"{name}\") FROM \"{table.name}\"), 0) + 1, false)"
                        ))

        print('복사 완료.')


if __name__ == '__main__':
    main()
