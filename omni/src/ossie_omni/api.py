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

"""A client for Omni's own Ossie endpoints.

Omni exports a model as an Ossie model, and imports one into a branch, at
`/api/unstable/models/{modelId}/ossie`. Omni does the translation there from
the resolved model, so it sees what the model files alone do not say: column
types, the warehouse's dialect, the SQL a view renders to. The file converter
in this package works from the files, with no Omni to ask.

Only the standard library is used. The API key travels as a bearer token, so
plain `http` is refused for any host but this machine.
"""

import json
import urllib.error
import urllib.parse
import urllib.request

from ._common import ConversionError

_PATH = "/api/unstable/models/{model_id}/ossie"
_LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}
TIMEOUT_SECONDS = 120


def _endpoint(base_url, model_id, params=None):
    parts = urllib.parse.urlsplit(str(base_url).strip())
    host = parts.hostname or ""
    if parts.scheme not in ("http", "https") or not host:
        raise ConversionError(
            f"'{base_url}' is not an Omni URL; give it as https://<org>.omni.co")
    local = host in _LOCAL_HOSTS or host.endswith(".localhost")
    if parts.scheme == "http" and not local:
        raise ConversionError(
            f"refusing to send an API key over plain http to '{host}'; use https")
    if parts.query or parts.fragment:
        raise ConversionError(f"'{base_url}' must be the instance's address only")
    path = parts.path.rstrip("/") + _PATH.format(
        model_id=urllib.parse.quote(str(model_id), safe=""))
    query = urllib.parse.urlencode(
        {k: v for k, v in (params or {}).items() if v is not None})
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, path, query, ""))


def _message(body):
    """The reason Omni gives in an error body, or the body's own first line."""
    try:
        parsed = json.loads(body)
    except ValueError:
        return body.strip().splitlines()[0][:500] if body.strip() else ""
    # Omni has two shapes: a route answers {"detail": ...} or {"message": ...},
    # and the layer that checks the key answers {"error": {"message": ...}}.
    for holder in (parsed, parsed.get("error") if isinstance(parsed, dict) else None):
        if isinstance(holder, dict):
            for key in ("message", "detail", "error"):
                if isinstance(holder.get(key), str):
                    return holder[key]
    return ""


def _call(url, api_key, body=None, ok=(200,)):
    if not api_key:
        raise ConversionError("no Omni API key; set OMNI_API_KEY")
    headers = {"Authorization": f"Bearer {api_key}", "Accept": "application/json"}
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=data, headers=headers,
                                     method="POST" if data is not None else "GET")
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
            status, text = response.status, response.read().decode("utf-8")
    except urllib.error.HTTPError as e:
        status, text = e.code, e.read().decode("utf-8", "replace")
    except (urllib.error.URLError, OSError) as e:
        reason = getattr(e, "reason", e)
        raise ConversionError(f"could not reach Omni at {url.split('?')[0]}: {reason}") from e
    if status not in ok:
        reason = _message(text) or "no reason given"
        raise ConversionError(f"Omni answered {status}: {reason}")
    try:
        parsed = json.loads(text)
    except ValueError as e:
        raise ConversionError(
            f"Omni answered {status} with a body that is not JSON") from e
    if not isinstance(parsed, dict):
        raise ConversionError(f"Omni answered {status} with a body that is not an object")
    return status, parsed


def fetch_ossie_model(base_url, model_id, api_key, *, scope=None, topic=None,
                      extensions=None, fmt=None, spec_version=None, branch_id=None):
    """Ask Omni to export a model as an Ossie model. Returns Omni's answer:
    `ossie_model` (the text), `format`, `spec_version` and `report`."""
    if scope == "topic" and not topic:
        raise ConversionError("a one-topic export needs the topic's name")
    if topic and scope != "topic":
        raise ConversionError("a topic can only be named with scope 'topic'")
    url = _endpoint(base_url, model_id, {
        "scope": scope, "topic": topic, "extensions": extensions, "format": fmt,
        "specVersion": spec_version, "branchId": branch_id})
    _, answer = _call(url, api_key)
    if not isinstance(answer.get("ossie_model"), str):
        raise ConversionError("Omni's answer has no `ossie_model` text")
    return answer


def send_ossie_model(base_url, model_id, api_key, ossie_model, *, save=False,
                     branch_id=None, on_conflict=None, topic_name=None, base_view=None):
    """Ask Omni to import an Ossie model. A dry run unless `save`: Omni says what
    it would write and writes nothing. A save goes to a branch. Returns Omni's
    answer: `saved`, `refused`, `files`, `report` and `validation_issues`.

    A save Omni refuses because the model already differs (409) is an answer,
    not an error: the body says what differs, and `refused` is true."""
    body = {"ossieModel": ossie_model, "dryRun": not save}
    for key, value in (("branchId", branch_id), ("onConflict", on_conflict),
                       ("topicName", topic_name), ("baseView", base_view)):
        if value is not None:
            body[key] = value
    _, answer = _call(_endpoint(base_url, model_id), api_key, body=body, ok=(200, 409))
    return answer
