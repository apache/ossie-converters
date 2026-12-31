# Licensed to the Apache Software Foundation (ASF) under one
# or more contributor license agreements.  See the NOTICE file
# distributed with this work for additional information
# regarding copyright ownership.  The ASF licenses this file
# to you under the Apache License, Version 2.0 (the
# "License"); you may not use this file except in compliance
# with the License.  You may obtain a copy of the License at
#
#   http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing,
# software distributed under the License is distributed on an
# "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY
# KIND, either express or implied.  See the License for the
# specific language governing permissions and limitations
# under the License.

"""Write and read a Unity Catalog conversion bundle on disk."""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import yaml

from ossie_unity_catalog.document import dump_json


def write_bundle(bundle: Mapping[str, Any], output: Path) -> None:
    """Write a deterministic artifact directory."""
    output.mkdir(parents=True, exist_ok=True)
    (output / "bundle.json").write_text(dump_json(bundle), encoding="utf-8")
    if bundle.get("catalog"):
        (output / "catalog.json").write_text(dump_json(bundle["catalog"]), encoding="utf-8")
    if bundle.get("schema"):
        (output / "schema.json").write_text(dump_json(bundle["schema"]), encoding="utf-8")
    tables_dir = output / "tables"
    tables_dir.mkdir(exist_ok=True)
    for table in bundle.get("tables") or []:
        (tables_dir / f"{table['name']}.json").write_text(dump_json(table), encoding="utf-8")
    views_dir = output / "metric_views"
    views_dir.mkdir(exist_ok=True)
    for view in bundle.get("metric_views") or []:
        (views_dir / f"{view['name']}.yaml").write_text(
            yaml.safe_dump(view["yaml"], sort_keys=False, allow_unicode=True),
            encoding="utf-8",
        )
    (output / "domain.json").write_text(dump_json(bundle["domain"]), encoding="utf-8")
    (output / "pages.json").write_text(dump_json(bundle.get("pages") or []), encoding="utf-8")
    (output / "page_links.json").write_text(
        dump_json(bundle.get("page_links") or []), encoding="utf-8"
    )
    (output / "tags.json").write_text(dump_json(bundle.get("tags") or []), encoding="utf-8")
    (output / "source.json").write_text(dump_json(bundle.get("source") or {}), encoding="utf-8")
    (output / "snippets.json").write_text(dump_json(bundle.get("snippets") or []), encoding="utf-8")
    (output / "ontology.ttl").write_text(bundle.get("turtle") or "", encoding="utf-8")
    (output / "warnings.json").write_text(dump_json(bundle.get("warnings") or []), encoding="utf-8")


def read_bundle(path: Path) -> dict[str, Any]:
    bundle_path = path / "bundle.json" if path.is_dir() else path
    return json.loads(bundle_path.read_text(encoding="utf-8"))
