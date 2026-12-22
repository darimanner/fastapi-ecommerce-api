---
description: Alembic migrations
paths: ["migrations/**", "src/ecommerce/modules/*/models.py"]
---

- Generate a migration with `make revision m="..."` and read it before committing: autogenerate does not catch every change, for example it sees a rename as a drop and an add.
- Never edit a migration that is already on `main`; add a new one.
- A change the running version cannot work with takes two releases, see `docs/architecture/deployment.md#migrations-in-cicd`.
