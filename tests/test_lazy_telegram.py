"""dom.lazy_telegram: aiogram's types are built when first used, and every one of them still can be."""

import json
import subprocess
import sys

BUILD_ALL = """
import json, re
import {first}
import aiogram.methods as methods, aiogram.types as types
from pydantic import BaseModel

models = [m for module in (types, methods) for m in (getattr(module, name) for name in module.__all__)
          if isinstance(m, type) and issubclass(m, BaseModel)]
built = sum(bool(getattr(types, name).__pydantic_complete__) for name in types.__all__ if hasattr(getattr(types, name), "model_rebuild"))
fields = {{}}
for model in models:
    model.model_rebuild()
    assert model.__pydantic_complete__, model
    fields[model.__name__] = sorted((name, re.sub(' at 0x[0-9a-f]+', '', str(f.annotation)), f.is_required()) for name, f in model.model_fields.items())
update = types.Update.model_validate({{"update_id": 1, "message": {{
    "message_id": 2, "date": 1, "chat": {{"id": 3, "type": "private"}}, "text": "hi",
    "reply_to_message": {{"message_id": 1, "date": 1, "chat": {{"id": 3, "type": "private"}}}}}}}})
print(json.dumps([built, len(models), fields, update.model_dump_json(exclude_none=True)]))
"""


def run(first):
    ran = subprocess.run([sys.executable, "-c", BUILD_ALL.format(first=first)], capture_output=True, text=True, check=True)
    return json.loads(ran.stdout)


def test_every_type_is_left_unbuilt_and_then_builds_as_aiogram_alone_builds_it():
    built, count, fields, update = run("dom.lazy_telegram")
    eager_built, eager_count, eager_fields, eager_update = run("aiogram.types")
    assert built == 0 and eager_built > 300  # what the import saves; if aiogram stops building them itself, drop the module
    assert (count, fields, update) == (eager_count, eager_fields, eager_update)


def test_importing_the_command_line_leaves_the_types_unbuilt():
    code = "import dom.cli, aiogram.types as t; print(t.PassportData.__pydantic_complete__, t.Update.__pydantic_complete__)"
    assert subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True).stdout.split() == ["False", "False"]
