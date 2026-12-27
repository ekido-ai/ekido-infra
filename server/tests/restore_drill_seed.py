"""Makes or checks one service's test data for restore_drill.sh, with that service's own code and its own database login.

    python restore_drill_seed.py coordinator|platform seed|check
"""

import os
import sys
from decimal import Decimal

from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

ROWS = '{"input": "डिलीवरी समय पर हुई, धन्यवाद 🙏", "answer": "positive", "split": "train"}\n'.encode() * 2000 + bytes(range(256)) * 50
service, action = sys.argv[1:]
engine = create_engine(os.environ["DATABASE_URL"])

with Session(engine) as session:
    if service == "coordinator":
        from ekido_core import jobkeys
        from ekido_coordinator import job_keys, jobs
        from ekido_coordinator.models import Checkpoint, Job, JobKey

        job_keys.configure(job_keys.make_wrapper("local", local_identity=os.environ["LOCAL_WRAP_IDENTITY"]))
        if action == "seed":
            for n in range(30):
                job = jobs.create_job(session, spec={"template": "synthetic-linear/v1", "note": f"जॉब {n}"}, policy={"metric": "accuracy"}, budget=Decimal("5.25"), deadline_seconds=600)
                session.flush()
                for step in range(3):
                    session.add(Checkpoint(job_id=job.id, manifest_hash=f"{n:032d}{step:032d}", logical_step=25 * (step + 1), fencing_token=1, state="COMMITTED", manifest={"step": step}, signer="0x0"))
            session.commit()
        else:
            found = session.scalars(select(Job)).all()
            assert len(found) == 30 and all(job.budget == Decimal("5.25") for job in found), len(found)
            keys = session.scalars(select(JobKey)).all()
            assert len(keys) == 30, len(keys)
            for row in keys:  # the wrapped keys must still open, or every encrypted checkpoint is lost
                assert jobkeys.unwrap_job_key(row.wrapped_identity, row.job_id, job_keys.get_wrapper()).recipient == row.recipient
            # The restored database must take new rows: sequences and defaults have to work too.
            jobs.create_job(session, spec={"after": "restore"}, policy={}, budget=Decimal("1"), deadline_seconds=600)
            session.rollback()
    else:
        import hashlib

        from ekido_platform.accounts import Org, OrgMember, UserEmail
        from ekido_platform.models import User
        from ekido_platform.v1_datasets import Dataset

        if action == "seed":
            for n in range(10):
                user, org = User(display_name=f"दुकान {n}"), Org(name=f"Test shop {n}")
                session.add_all([user, org])
                session.flush()
                session.add_all([UserEmail(user_id=user.id, email=f"drill{n}@example.com"), OrgMember(org_id=org.id, user_id=user.id, role="owner"),
                                 Dataset(org_id=org.id, recipe_id="review-sentiment", sha256=hashlib.sha256(ROWS).hexdigest(), bytes=len(ROWS), train_rows=2000, test_rows=0, content=ROWS)])
            session.commit()
        else:
            found = session.scalars(select(Dataset)).all()
            assert len(found) == 10 and all(row.content == ROWS for row in found), "a dataset did not come back byte for byte"
            session.add(User(display_name="after the restore"))
            session.flush()
            session.rollback()
print(f"{service} {action}: ok")
