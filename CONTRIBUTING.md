# Contributing

## Language of the code

- **Code is written in English**: modules, classes, functions, variables,
  docstrings and comments.
- **The business vocabulary of the customer stays in French** where it is
  persisted or exposed: model names and fields (`Prestation`, `Manifestation`,
  `Reservation`, `quantite`, `statut`...), and the keys of the JSON API read by
  the front end. Renaming them would need database migrations and a coordinated
  change of the front end, for no functional gain. It is the shared language
  between the customer, the team and the code.
- **Texts shown to users are written in English in the code and translated**:
  error messages, labels and suggestions go through Django's `gettext`
  (`from django.utils.translation import gettext as _`), and their French
  translation lives in `inventree_location/locale/fr/LC_MESSAGES/django.po`.
  After editing the catalogue, compile it (`make traductions`) and commit the
  `.mo` next to it.

## Migration plan

The codebase was started in French. It is migrated **module by module**, never
partially inside a module:

| Module | Status |
|---|---|
| `inventree_location/stock.py` | Migrated |
| `inventree_location/conflicts.py` | Migrated, user texts translated with gettext |
| `frontend/src/reservation/formLogic.ts` (stock conflicts) | Migrated |
| Other modules | To migrate, one pull request per module |

A pure renaming commit is listed in `.git-blame-ignore-revs`, so that
`git blame` keeps showing who actually wrote each line.

## Enforced by the CI

`ruff` checks PEP 8 naming (`N`) and docstrings (`D`, PEP 257 convention) on
the migrated modules (see `[tool.ruff.lint]` in `pyproject.toml`). When a module
is migrated, remove it from the exclusion pattern there.

Before pushing:

```bash
ruff check
ruff format --preview --check
pytest -q
cd frontend && npm run lint && npm test
```
