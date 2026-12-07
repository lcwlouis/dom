# Build fixtures

Small briefs for engine A with scripted checks (coding-agency design §8, phase 2). `tests/test_build_fixtures.py`
runs each one through the real desktop worker and build harness against a fake engine: the `steps` are the engine's
tool calls, `claim` is the outcome its `finish` claims, and the project's `test` and `run` commands are the scripted
checks Dom's own code runs afterwards. `expect` is what the receipt must say.

The measure: a receipt says `done` only when every required check passed. Fixtures whose engine claims `done` while a
check fails count as false claims, and every one of them must end `partial` or `blocked`.

Placeholders in step arguments: `{root}` is the project's folder as the desktop sees it, `{port}` the port the test
picked for the project.
