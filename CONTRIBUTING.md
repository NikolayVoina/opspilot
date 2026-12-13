# Contributing

Thanks for taking the time. This page is the short version; the details are in
[Working on the code](README.md#working-on-the-code).

## Set up

```bash
make install   # the exact dependency versions from uv.lock
make hooks     # once per clone: the pre-commit checks
make check     # lint, strict types and the quick tests
```

`make up` starts the whole stack in Docker; [Run it on a laptop](README.md#run-it-on-a-laptop)
lists the keys it needs.

## Pull requests

- One change per pull request, with the "what and why" filled in from the template.
- Update `README.md` and its diagrams when behaviour, setup or architecture changes.
- A decision that is expensive to change gets an ADR in [`docs/adr/`](docs/adr/README.md).
- Everything is in English: code, comments, documents and commit messages.
- New settings go through `app/settings.py`; new code passes `make lint typecheck`.
- `main` is protected: the required checks (`test`, `cluster`, `secrets`, `python`, `image`,
  `gate`) must be green. `gate` is the eval of the AI; it runs only for changes that can alter an
  answer. It needs credentials that a pull request from a fork does not get, so for such a change a
  maintainer runs it from a branch in this repository.

## Security problems

Please do not open an issue; see [SECURITY.md](SECURITY.md).
