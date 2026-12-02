# Layers & Flow

> Status: partially implemented
>
> Implemented: the generic repository, the Unit of Work, `CRUDService`, and the `auth`, `brands`, `categories`, `products`, `cart` and `orders` modules (orders: checkout, the customer read and cancel routes, and the admin list, read and status change routes). Planned: domain events published from services.

## Request flow

```
HTTP Request
    │
    ▼
Router  ──► Pydantic Schema (validation)
    │
    ▼
Service  ──► Domain rules, exceptions
    │
    ▼
Unit of Work  ──► transaction begin
    │
    ▼
Repository  ──► SQLAlchemy queries
    │
    ▼
DB
    │
    ▼
ORM Model  ──► Pydantic Schema (response)
    │
    ▼
HTTP Response
```

## Responsibilities

### Router (`modules/{m}/router.py`)

**HTTP only**:

- Accepts a Pydantic schema (input validation)
- Calls the service
- Returns a Pydantic schema (response)
- No business logic, no SQL, no `if-else` about domain rules

```python
def get_service(uow: UoW) -> BrandService:
    return CRUDService(uow, lambda: uow.brands)


Service = Annotated[BrandService, Depends(get_service)]


@admin_router.post("", response_model=BrandRead, status_code=201)
async def create_brand(service: Service, payload: BrandCreate) -> Brand:
    return await service.create(payload)
```

Each module has a public `router` (`/api/v1/brands`) and an `admin_router` (`/api/v1/admin/brands`) for writes. Every `admin_router` declares `dependencies=[Depends(requires(Permission.X_WRITE))]`, so a request needs a Bearer token whose role holds that permission (401 without a valid token, 403 without the permission).

### Service (`modules/{m}/service.py`)

**Business logic**:

- Applies domain rules
- Orchestrates one or more repositories through the UoW
- Raises domain exceptions
- Publishes domain events (planned)
- **Depends only on Protocol abstractions** (UoW, Cache), not on SQLAlchemy

Standard CRUD needs no service class of its own: `core/crud.py::CRUDService[Model, Create, Update]` gives `get`, `list_offset`, `create`, `replace` (PUT), `update` (PATCH, only the fields sent) and `delete`, each in one transaction. A module writes a service only when it has rules, and puts them in the `_before_write` hook, which runs inside the write transaction. `_after_write` runs after the commit; catalog services use it to bump the count cache version ([Caching](caching-and-tasks.md#count-cache)):

```python
class CategoryTree(Repository[Category], Protocol):
    async def lock_tree(self) -> None: ...
    async def path_to_root(self, category_id: UUID) -> list[UUID]: ...

    ...


class CategoryUnitOfWork(UnitOfWork, Protocol):
    @property
    def categories(self) -> CategoryTree: ...


class CategoryService(CRUDService[Category, CategoryCreate, CategoryUpdate]):
    async def _before_write(
        self, entity: Category | None, values: dict[str, Any]
    ) -> None: ...  # cycle and depth checks on parent_id, under a tree lock
```

The service declares the repository methods and the slice of the Unit of Work it needs as Protocols, so it imports neither the app-level UoW nor the SQLAlchemy repository. The UoW member is a read-only property: a plain Protocol attribute would be invariant, and `AppUnitOfWork` declares the concrete `CategoryRepository`.

### Repository (`modules/{m}/repository.py`)

**Database queries only**:

- Inherits from `SQLAlchemyRepository[Model]` (`infrastructure/repository.py`): get, add, bulk add, update, delete and both pagination styles out of the box
- Adds specific queries (tree walks, filtered listings through `_slice`)
- Contains no business logic, and no pre-check queries for uniqueness: the database constraint decides, and the violation is mapped to 409/422 centrally

```python
class CategoryRepository(SQLAlchemyRepository[Category]):
    model = Category

    async def path_to_root(self, category_id: UUID) -> list[UUID]:
        up = (
            select(Category.id, Category.parent_id)
            .where(Category.id == category_id)
            .cte("up", recursive=True)
        )
        up = up.union(
            select(Category.id, Category.parent_id).join(
                up, Category.id == up.c.parent_id
            )
        )
        return list(await self.session.scalars(select(up.c.id)))
```

### Unit of Work

**Transaction boundary** (`infrastructure/unit_of_work.py`):

- Groups repositories into one transaction
- Nothing persists without an explicit `commit()`; exit, early return or an exception roll back
- The service never works with `session` directly

`SQLAlchemyUnitOfWork` owns the session lifecycle. The app-level subclass in `src/ecommerce/uow.py` (the composition root, so `core/` stays module-agnostic) attaches every module's repository in `_init_repositories()`, and routers get it through the `UoW` dependency:

```python
class AppUnitOfWork(SQLAlchemyUnitOfWork):
    brands: BrandRepository
    categories: CategoryRepository

    def _init_repositories(self) -> None:
        self.brands = BrandRepository(self.session)
        self.categories = CategoryRepository(self.session)
```

```python
# Simplified from OrderService.checkout in modules/orders/service.py.
async with uow:
    cart_id, lines = await uow.orders.lock_cart(user_id)
    for line in lines:
        await uow.orders.reserve(line.variant_id, line.quantity)
    order = await uow.orders.place(user_id, lines, currency, expires_at)
    await uow.orders.empty_cart(cart_id)
    await uow.commit()  # stock, order and cart together, or nothing
```

## Prohibitions

- The router **does not call** a Repository directly
- The service **does not work** with `Session` directly (only through the UoW)
- A repository **does not return** Pydantic schemas (only ORM models)
- ORM models **do not leak** into an HTTP response without a projection through a schema
- The service **does not import** `HTTPException` (only domain exceptions)

## Where the logic lives

| Where | What |
|-------|------|
| Router | HTTP format, status codes |
| Schema | Structural validation (types, lengths, formats) |
| Service | Business rules, orchestration |
| Domain Model / Value Object | Invariants ("price ≥ 0", "order status changes along a graph") |
| Repository | SQL and projections |
| DB constraint | Integrity (FK, unique, check) |

The rule: **duplicated validation beats missing validation**. Pydantic catches "not a number in the price field", the service catches "price ≤ 0", the DB enforces `CHECK (price >= 0)`. Each layer protects itself.
