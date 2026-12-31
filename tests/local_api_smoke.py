"""Exercise the DS CLI against localhost without accessing the real Keychain."""

import http.server
import importlib.util
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import threading
from email.parser import BytesParser
from urllib.parse import parse_qs, urlsplit

root = pathlib.Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(root))
import skill_feedback


def load(name):
    s = importlib.util.spec_from_file_location(name, root / (name + ".py"))
    m = importlib.util.module_from_spec(s)
    s.loader.exec_module(m)
    return m


init = load("init_ds_token")
init._is_macos = lambda: True  # This test uses the fake Swift Keychain helper below.
wrapper = load("run_with_keychain_token")
task = {
    "code": 10,
    "version": 1,
    "projectCode": 1,
    "name": "SQL fixture",
    "taskType": "SQL",
    "taskParams": {"sql": "SELECT * FROM demo.events"},
}
definition = {
    "processDefinition": {
        "code": 2,
        "id": 3,
        "projectCode": 1,
        "name": "fixture",
        "version": 1,
        "releaseState": "OFFLINE",
        "locations": json.dumps([{"taskCode": 10, "x": 0, "y": 0}]),
    },
    "taskDefinitionList": [task],
    "processTaskRelationList": [
        {
            "preTaskCode": 0,
            "preTaskVersion": 0,
            "postTaskCode": 10,
            "postTaskVersion": 1,
        }
    ],
}
project = "/projects/{projectCode}"
defs = project + "/process-definition/{code}"
paths = {
    "/projects": "queryProjectListPaging_1",
    project + "/process-definition": "queryProcessDefinitionListPaging",
    defs: "queryProcessDefinitionByCode",
    defs + "/tasks": "getNodeListByDefinitionCode",
    project + "/task-definition/{code}": "queryTaskDefinitionDetail",
    project + "/schedules": "queryScheduleListPaging",
    project + "/process-instances": "queryProcessInstanceList",
    project + "/process-instances/{id}": "queryProcessInstanceById",
    project + "/process-instances/{id}/tasks": "queryTaskListByProcessId",
    "/log/detail": "queryLog_1",
    "/users/get-user-info": "getUserInfo",
    "/resources/base-dir": "queryResourceBaseDir",
}
state = {
    "version": "3.2.0",
    "active": False,
    "broken": False,
    "repeat": False,
    "overlap": False,
    "redirect_docs": False,
    "bad_count": False,
    "online": False,
    "allow_writes": False,
    "schedule_created": False,
    "schedule": None,
    "foreign_instance": False,
    "start_form": None,
    "tracked_rows": [],
    "numeric_trigger": False,
    "tracked_state": "SUCCESS",
    "action_state": "FAILURE",
    "uploaded": None,
    "bad_download": False,
    "no_write_effect": False,
}
calls = []
preview_path = "/projects/1/schedules/preview"


class API(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        calls.append(("POST", self.path))
        url = urlsplit(self.path)
        if state["allow_writes"] and self.headers.get("token") == "fixture-token":
            fields = parse_qs(url.query)
            if url.path.startswith("/projects/1/executors/"):
                body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                form = parse_qs(body.decode(), keep_blank_values=True)
                if url.path.endswith("/start-process-instance"):
                    state["start_form"] = form
                else:
                    if form.get("executeType") != ["START_FAILURE_TASK_PROCESS"]:
                        self.send_error(400)
                        return
                    state["action_state"] = "SUBMITTED_SUCCESS"
                self.send_json(
                    {
                        "code": 0,
                        "data": "9223372036854775000"
                        if url.path.endswith("/start-process-instance")
                        else None,
                    }
                )
                return
            if url.path == "/resources":
                body = self.rfile.read(int(self.headers["Content-Length"]))
                content_type = self.headers["Content-Type"].encode()
                message = BytesParser().parsebytes(
                    b"Content-Type: " + content_type + b"\r\n\r\n" + body
                )
                parts = {
                    part.get_param(
                        "name", header="content-disposition"
                    ): part.get_payload(decode=True)
                    for part in message.get_payload()
                }
                if parts.get("currentDir") != b"hdfs://fixture/resources/":
                    self.send_error(400)
                    return
                state["uploaded"] = (
                    "hdfs://fixture/resources/" + parts["name"].decode(),
                    parts["file"],
                )
                self.send_json({"code": 0, "data": None})
                return
            if url.path == "/projects/1/process-definition/2/release":
                state["online"] = fields["releaseState"] == ["ONLINE"]
                self.send_json({"code": 0, "data": None})
                return
            if url.path == "/projects/1/schedules":
                schedule = json.loads(fields["schedule"][0])
                state["schedule_created"] = True
                state["schedule"] = {"id": 9, **schedule}
                self.send_json({"code": 0, "data": state["schedule"]})
                return
            if url.path in (
                "/projects/1/schedules/9/online",
                "/projects/1/schedules/9/offline",
            ):
                if not state["no_write_effect"]:
                    state["schedule"]["releaseState"] = url.path.rsplit("/", 1)[
                        1
                    ].upper()
                self.send_json({"code": 0, "data": None})
                return
        if url.path != preview_path or self.headers.get("token") != "fixture-token":
            self.send_error(405)
            return
        schedule = json.loads(parse_qs(url.query)["schedule"][0])
        if schedule["timezoneId"] != "Asia/Shanghai":
            self.send_error(400)
            return
        self.send_json({"code": 0, "data": ["2035-01-01 16:00:00"]})

    def do_PUT(self):
        calls.append(("PUT", self.path))
        if (state["allow_writes"] and self.headers.get("token") == "fixture-token"
                and urlsplit(self.path).path == "/projects/1/process-definition/2"):
            fields = parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode())
            tasks = json.loads(fields["taskDefinitionJson"][0])
            uploaded = {row["code"]: json.loads(row["taskParams"]) for row in tasks}
            definition["processDefinition"]["version"] += 1
            for row in definition["taskDefinitionList"]:
                if uploaded[row["code"]] != row["taskParams"]:
                    row["taskParams"] = uploaded[row["code"]]
                    row["version"] += 1
            if state.get("bad_sql_readback"):
                definition["taskDefinitionList"][-1]["taskParams"]["sql"] = "unexpected"
            for edge in definition["processTaskRelationList"]:
                edge["processDefinitionVersion"] = definition["processDefinition"]["version"]
                edge["postTaskVersion"] = task["version"]
            self.send_json({"code": 0, "data": True})
            return
        self.send_error(405)

    def send_json(self, data):
        if (
            state["numeric_trigger"]
            and data.get("data") == "9223372036854775000"
        ):
            body = b'{"code":0,"data":9223372036854775000}'
        else:
            body = json.dumps(data).encode()
        self.send_response(200)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = urlsplit(self.path).path
        calls.append(("GET", self.path))
        if path == "/v3/api-docs" and state["redirect_docs"]:
            self.send_response(302)
            self.send_header("Location", "/fixture/alternate-docs")
            self.end_headers()
            return
        if path == "/v3/api-docs":
            data = {
                "info": {"version": state["version"]},
                "paths": {p: {"get": {"operationId": v}} for p, v in paths.items()},
            }
            data["paths"][project + "/executors/start-process-instance"] = {
                "post": {"operationId": "startProcessInstance"}
            }
            data["paths"][project + "/executors/execute"] = {
                "post": {"operationId": "execute_1"}
            }
            data["paths"]["/resources"] = {"post": {"operationId": "createResource"}}
            data["paths"]["/resources/list"] = {
                "get": {"operationId": "queryResourceList"}
            }
            data["paths"]["/resources/download"] = {
                "get": {"operationId": "downloadResource"}
            }
            data["paths"][project + "/schedules/preview"] = {
                "post": {"operationId": "previewSchedule"}
            }
            data["paths"][project + "/schedules"]["post"] = {
                "operationId": "createSchedule_1"
            }
            data["paths"][project + "/schedules/{id}/online"] = {
                "post": {"operationId": "publishScheduleOnline"}
            }
            data["paths"][project + "/schedules/{id}/offline"] = {
                "post": {"operationId": "offlineSchedule"}
            }
            data["paths"]["/v2/workflows/{code}"] = {"put": {"operationId": "updateWorkflow"}}
            data["paths"][project + "/task-definition/{code}"]["put"] = {"operationId": "updateTaskDefinition_1"}
            data["paths"][defs]["put"] = {
                "operationId": "updateProcessDefinition",
                "parameters": [{"name": key, "in": "query"} for key in (
                    "name", "description", "globalParams", "locations", "timeout",
                    "taskRelationJson", "taskDefinitionJson", "executionType",
                )],
            }
            data["paths"][defs + "/release"] = {
                "post": {"operationId": "releaseProcessDefinition"}
            }
            data["paths"][project + "/process-instances/trigger"] = {
                "get": {"operationId": "queryProcessInstancesByTriggerCode"}
            }
        elif self.headers.get("token") != "fixture-token":
            self.send_error(401)
            return
        else:
            if path == "/projects":
                data = {
                    "total": 1,
                    "totalList": [{"id": 1, "code": 1, "name": "fixture project"}],
                }
            elif path == "/projects/1/process-definition":
                data = {"total": 1, "totalList": [definition["processDefinition"]]}
            elif path.endswith("/process-definition/2"):
                data = json.loads(json.dumps(definition))
                if state["online"]:
                    data["processDefinition"]["releaseState"] = "ONLINE"
                if state["broken"]:
                    data["processDefinition"]["locations"] = "[]"
            elif path.endswith("/task-definition/10"):
                data = task
            elif path.endswith("/process-definition/2/tasks"):
                data = [task]
            elif path.endswith("/process-instances"):
                page = int(parse_qs(urlsplit(self.path).query)["pageNo"][0])
                if state["overlap"]:
                    ids = [20, 21] if page == 1 else [21, 22]
                    data = {
                        "total": 4,
                        "totalList": [
                            {"id": item, "state": "SUCCESS", "processDefinitionCode": 2}
                            for item in ids
                        ],
                    }
                elif state["active"]:
                    data = {
                        "total": 2,
                        "totalList": [
                            {
                                "id": 20 if state["repeat"] else 19 + page,
                                "processDefinitionCode": 2,
                                "state": "RUNNING" if page == 1 else "SUCCESS",
                            }
                        ],
                    }
                else:
                    data = {"total": 0, "totalList": []}
            elif path.endswith("/schedules"):
                data = {
                    "total": 0 if state["bad_count"] else 1,
                    "totalList": [
                        {
                            "id": 5,
                            "processDefinitionCode": 2,
                            "releaseState": "ONLINE",
                            "crontab": "0 0 16 * * ? *",
                            "timezoneId": "Asia/Shanghai",
                            "startTime": "2035-01-01 00:00:00",
                            "endTime": "2036-01-01 00:00:00",
                        }
                    ],
                }
                if state["schedule"] is not None:
                    data["totalList"].append(state["schedule"])
                    data["total"] += 1
            elif path.endswith("/process-instances/trigger"):
                if parse_qs(urlsplit(self.path).query).get("triggerCode") != [
                    "9223372036854775000"
                ]:
                    self.send_error(400)
                    return
                data = state["tracked_rows"]
            elif path.endswith("/process-instances/8"):
                data = {
                    "id": 8,
                    "state": state["tracked_state"],
                    "processDefinitionCode": 2,
                }
            elif path.endswith("/process-instances/8/tasks"):
                data = {
                    "taskList": [
                        {
                            "id": 80,
                            "taskCode": 10,
                            "state": "SUCCESS",
                            "varPool": json.dumps(
                                [{"prop": "written_rows", "value": "42"}]
                            ),
                        }
                    ]
                }
            elif path.endswith("/process-instances/6"):
                data = {
                    "id": 6,
                    "state": state["action_state"],
                    "processDefinitionCode": 3 if state["foreign_instance"] else 2,
                }
            elif path.endswith("/process-instances/6/tasks"):
                data = [{"id": 7, "name": "fixture", "state": "FAILURE"}]
            elif path == "/log/detail":
                data = "ERROR SQLState PRIVATE_FIXTURE"
            elif path == "/users/get-user-info":
                data = {"userName": "fixture"}
            elif path == "/resources/list":
                data = [{"fullName": state["uploaded"][0]}] if state["uploaded"] else []
            elif path == "/resources/download":
                requested = parse_qs(urlsplit(self.path).query).get("fullName", [])
                if not state["uploaded"] or requested != [state["uploaded"][0]]:
                    self.send_error(404)
                    return
                self.send_response(200)
                self.end_headers()
                self.wfile.write(
                    b"mismatch" if state["bad_download"] else state["uploaded"][1]
                )
                return
            elif path == "/resources/base-dir":
                data = "hdfs://fixture/resources"
            else:
                self.send_error(404)
                return
            data = {"code": 0, "data": data}
        self.send_json(data)


server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), API)
threading.Thread(target=server.serve_forever, daemon=True).start()
base = f"http://127.0.0.1:{server.server_port}"
failures = []


def check(label, ok):
    print(("PASS " if ok else "FAIL ") + label)
    if not ok:
        failures.append(label)


transport = load("ds_transport")
trusted_urls = [
    "http://127.0.0.1:12345/dolphinscheduler",
    "http://192.168.10.20:8080/dolphinscheduler",
    "http://172.16.1.35:12345/dolphinscheduler",
    "http://10.4.2.1:12345/dolphinscheduler",
    "http://[fd00::1]:12345/dolphinscheduler",
]
rejected_urls = [
    "http://192.0.2.10:8080/dolphinscheduler",
    "http://ds.example.test:8080/dolphinscheduler",
]
def rejects_http(url):
    try:
        transport.validate_endpoint(url)
    except ValueError:
        return True
    return False

check(
    "HTTP allowed for loopback and private intranet addresses only",
    all(transport.validate_endpoint(url) == url for url in trusted_urls)
    and all(rejects_http(url) for url in rejected_urls),
)


with tempfile.TemporaryDirectory() as tmp:
    p = pathlib.Path(tmp)
    skill_feedback.EVENTS = p / "usage.jsonl"
    os.environ["DS_SKILL_FEEDBACK"] = "1"
    swift = p / "swift"
    swift.write_text(
        '#!/bin/sh\ncase "$2" in check) echo present;; read) echo fixture-token;; *) exit 2;; esac\n'
    )
    swift.chmod(0o700)
    os.environ.update(DS_URL=base, PATH=tmp + os.pathsep + os.environ["PATH"])
    os.environ.pop("DS_DEFAULT_UPLOAD_DIR", None)
    init.CONFIG_DIR = p / "local"
    init.CONFIG_FILE = init.CONFIG_DIR / "environment.json"
    sys.argv = ["init", "--offline"]
    before = len(calls)
    check(
        "offline initialization, zero requests and no default upload directory",
        init.main() == 0
        and len(calls) == before
        and json.loads(init.CONFIG_FILE.read_text())["DS_DEFAULT_UPLOAD_DIR"] is None
        and init.CONFIG_FILE.stat().st_mode & 0o777 == 0o600,
    )
    wrapper.CONFIG_FILE = init.CONFIG_FILE
    sys.argv = ["wrapper", "ds-ops", "inspect", "--project", "1", "--code", "2"]
    check("installed wrapper and injected token", wrapper.main() == 0)
    with skill_feedback.EVENTS.open() as events:
        check(
            "wrapper records only known command and outcome",
            json.loads(events.readline()) == {"command": "inspect", "outcome": "ok"},
        )
    for _ in range(3):
        skill_feedback.record("monitor", 2)
    skill_feedback.record("check-workflow", 1)
    skill_feedback.record("arbitrary-private-argument", 2)
    with skill_feedback.EVENTS.open() as events:
        report = skill_feedback.candidates(events, 3)
    check(
        "usage generates maintenance candidate without arbitrary inputs",
        [entry["command"] for entry in report["candidates"]] == ["monitor"]
        and "arbitrary-private-argument" not in skill_feedback.EVENTS.read_text()
        and skill_feedback.EVENTS.stat().st_mode & 0o777 == 0o600,
    )
    before = len(calls)
    sys.argv = [
        "wrapper",
        "check-workflow",
        "--project-code",
        "1",
        "--workflow-code",
        "2",
        "--url",
        base,
    ]
    check(
        "wrapper rejects endpoint override before a request",
        wrapper.main() == 2 and len(calls) == before,
    )
    config = json.loads(init.CONFIG_FILE.read_text())
    init.CONFIG_FILE.write_text(json.dumps({**config, "DS_URL": "http://192.0.2.1"}))
    sys.argv = ["wrapper", "ds-ops", "projects"]
    check(
        "wrapper refuses credentials over remote HTTP",
        wrapper.main() == 2 and len(calls) == before,
    )
    sys.argv = ["init", "--refresh"]
    before_refresh = init.CONFIG_FILE.read_bytes()
    check(
        "refresh rejects configured remote HTTP without editing it",
        init.main() == 2 and init.CONFIG_FILE.read_bytes() == before_refresh,
    )
    init.CONFIG_FILE.write_text(json.dumps(config))
    check(
        "refresh verifies and fills directory in existing config",
        init.main() == 0
        and json.loads(init.CONFIG_FILE.read_text())["DS_DEFAULT_UPLOAD_DIR"]
        == "hdfs://fixture/resources",
    )
    init.CONFIG_FILE.unlink()
    sys.argv = ["init", "--reuse-existing-keychain"]
    check(
        "existing token and API resource directory",
        init.main() == 0
        and json.loads(init.CONFIG_FILE.read_text())["DS_DEFAULT_UPLOAD_DIR"]
        == "hdfs://fixture/resources",
    )
    env = dict(os.environ, DS_TOKEN="fixture-token")

    def cli(*args, token="fixture-token"):
        return subprocess.run(
            [
                "node",
                str(root / "ds_ops.mjs"),
                args[0],
                "--project",
                "1",
                "--code",
                "2",
                *args[1:],
            ],
            env=dict(env, DS_TOKEN=token),
            check=False,
            capture_output=True,
            text=True,
            timeout=8,
        )

    def preflight():
        return subprocess.run(
            [
                sys.executable,
                str(root / "check_workflow.py"),
                "--url",
                base,
                "--project-code",
                "1",
                "--workflow-code",
                "2",
            ],
            env=env,
            check=False,
            capture_output=True,
            text=True,
            timeout=8,
        )

    state["active"] = True
    before = len(calls)
    blocked = cli("release", "--apply", "true")
    check(
        "release blocks active instances before POST",
        blocked.returncode != 0 and not any(m != "GET" for m, _ in calls[before:]),
    )
    check("project discovery", json.loads(cli("projects").stdout)[0]["code"] == 1)
    check("workflow discovery", json.loads(cli("workflows").stdout)[0]["code"] == 2)
    state["online"] = True
    r = cli("monitor", "--from", "2035-01-01 00:00:00", "--preview-next", "true")
    report = json.loads(r.stdout) if r.returncode == 0 else {}
    check(
        "monitor returns active, historical and planned runs",
        report.get("active", [{}])[0].get("id") == 20
        and report.get("history", [{}])[0].get("id") == 21
        and report.get("schedules", [{}])[0].get("previewTimes")
        == ["2035-01-01 16:00:00"]
        and any("startDate=" in path for _, path in calls),
    )
    state["online"] = False
    before = len(calls)
    r = cli("monitor", "--preview-next", "true")
    check(
        "offline workflow skips schedule preview",
        r.returncode == 0
        and json.loads(r.stdout)["schedules"][0]["previewTimes"] is None
        and all(method == "GET" for method, _ in calls[before:]),
    )
    r = cli("inspect")
    check(
        "paginate and distinguish active instances",
        r.returncode == 0
        and [x["id"] for x in json.loads(r.stdout)["activeInstances"]] == [20],
    )
    r = cli("update-workflow-info", "--description", "new", "--dry-run", "true")
    check(
        "active instance blocks change",
        r.returncode != 0 and "Active instances exist" in r.stderr,
    )
    state["repeat"] = True
    r = cli("inspect")
    check(
        "repeated page fails closed", r.returncode != 0 and "Repeated page" in r.stderr
    )
    state["repeat"] = state["active"] = False
    state["overlap"] = True
    r = cli("inspect")
    check(
        "overlapping pagination IDs are rejected",
        r.returncode != 0 and "duplicate row" in r.stderr,
    )
    state["overlap"] = False
    state["redirect_docs"] = True
    before = len(calls)
    check(
        "Node and Python clients refuse same-server redirection",
        cli("inspect").returncode != 0
        and preflight().returncode == 2
        and all(path == "/v3/api-docs" for _, path in calls[before:]),
    )
    state["redirect_docs"] = False
    r = cli("update-workflow-info", "--description", "new", "--dry-run", "true")
    check(
        "dry-run generates diff", r.returncode == 0 and json.loads(r.stdout)["dryRun"]
    )
    r = cli("inspect-instance", "--id", "6")
    check(
        "failure log classification omits raw log",
        r.returncode == 0
        and "SQLState" in r.stdout
        and "PRIVATE_FIXTURE" not in r.stdout,
    )
    state["foreign_instance"] = True
    before = len(calls)
    r = cli("inspect-instance", "--id", "6")
    check(
        "foreign instance is rejected before tasks and logs",
        r.returncode != 0
        and not any("/tasks" in path or "/log/" in path for _, path in calls[before:]),
    )
    state["foreign_instance"] = False
    cyclic = json.loads(json.dumps(definition))
    cyclic["processTaskRelationList"].append(
        {
            "preTaskCode": 10,
            "preTaskVersion": 1,
            "postTaskCode": 10,
            "postTaskVersion": 1,
        }
    )
    check(
        "DAG preflight rejects cyclic dependency",
        "工作流依赖存在环" in load("check_workflow").validate_definition(cyclic),
    )
    duplicated = json.loads(json.dumps(definition))
    duplicated["processTaskRelationList"].append(
        duplicated["processTaskRelationList"][0]
    )
    check(
        "DAG preflight reports duplicate dependency edge",
        "存在重复依赖边" in load("check_workflow").validate_definition(duplicated),
    )
    check("invalid token rejected", cli("inspect", token="invalid").returncode != 0)
    r = preflight()
    check("authenticated DAG preflight", r.returncode == 0)
    if r.returncode:
        print(r.stderr.strip())
    state["broken"] = True
    r = preflight()
    check("invalid DAG reports issue", r.returncode == 1 and "Task Code" in r.stdout)
    state["bad_count"] = True
    check("CLI rejects excess schedule rows", cli("inspect").returncode != 0)
    check(
        "DAG preflight rejects inconsistent schedule totals",
        preflight().returncode == 2,
    )
    state["bad_count"] = False
    state["version"] = "3.4.0"
    check(
        "unsupported API rejected",
        cli("inspect").returncode != 0 and preflight().returncode == 2,
    )
    check(
        "read-only operations send GET and the schedule preview only",
        all(
            "/login" not in p
            and (m == "GET" or (m == "POST" and urlsplit(p).path == preview_path))
            for m, p in calls
        ),
    )
    state["version"] = "3.2.0"
    state["allow_writes"] = True
    state["online"] = False
    def preview(*args):
        before = len(calls)
        result = cli(*args)
        return (result.returncode == 0 and json.loads(result.stdout).get("dryRun") is True
                and all(method == "GET" for method, _ in calls[before:]))

    info = ("update-workflow-info", "--description", "preview")
    for flags in ((), ("--dry-run",), ("--dry-run=true",), ("--dry-run", "true"), ("--apply", "false")):
        check(f"preview without PUT {flags}", preview(*info, *flags))
    for flags in (("--apply",), ("--apply", "yes"), ("--apply=true", "--dry-run"),
                  ("--dry-run=false",), ("--dry-run", "bad"), ("--apply=true", "--apply=true"),
                  ("--dryrun", "--apply=true"), ("--apply=true", "--file", "x"),
                  ("--apply=true", "stray"), ("--description", "--apply=true")):
        before = len(calls)
        result = cli(*info, *flags)
        check(f"reject malformed flags before network {flags}", result.returncode != 0 and len(calls) == before)
    sql_path = pathlib.Path(tmp) / "updates.json"
    batch = ("update-definition", "--sql-updates-file", str(sql_path))
    definition["taskDefinitionList"].append({**task, "code": 11, "taskType": "SHELL", "taskParams": {"rawScript": "echo demo"}})
    for patch in ({"10": "SELECT 2", "999": "SELECT 3"}, {"11": "SELECT 2"},
                  {"10": 42}, {"10": "   "}, {"10": None}, {"010": "SELECT 2"}, [], None):
        sql_path.write_text(json.dumps(patch))
        before = len(calls)
        results = [cli(*batch, *flags) for flags in [("--dry-run",), ("--apply=true",)]]
        check(f"reject invalid SQL batch {patch} before PUT", all(r.returncode != 0 for r in results)
              and all(method == "GET" for method, _ in calls[before:]))
    sql_path.write_text(json.dumps({"10": "SELECT 2"}))
    check("single task defaults to preview", preview("update-task", "--task-code", "10", "--sql-updates-file", str(sql_path)))
    definition["taskDefinitionList"][1] = dict(task)
    before = len(calls)
    result = cli(*batch, "--apply=true")
    check("reject ambiguous task before PUT", result.returncode != 0 and all(m == "GET" for m, _ in calls[before:]))
    definition["taskDefinitionList"][1]["code"] = 11
    sql_path.write_text(json.dumps({"10": "SELECT 2", "11": "SELECT 3"}))
    check("valid batch defaults to preview", preview(*batch))
    before = len(calls)
    result = cli(*batch, "--apply=true")
    check("explicit apply updates and verifies both SQL tasks once", result.returncode == 0
          and [row["taskParams"]["sql"] for row in definition["taskDefinitionList"]] == ["SELECT 2", "SELECT 3"]
          and len(json.loads(result.stdout)["diff"]["changedTasks"]) == 2
          and [m for m, _ in calls[before:] if m != "GET"] == ["PUT"])
    state["bad_sql_readback"] = True
    sql_path.write_text(json.dumps({"10": "SELECT 4", "11": "SELECT 5"}))
    before = len(calls)
    result = cli(*batch, "--apply", "true")
    check("reject mismatched batch SQL readback without retry", result.returncode != 0
          and "Task params readback mismatch" in result.stderr
          and [m for m, _ in calls[before:] if m != "GET"] == ["PUT"])
    state["bad_sql_readback"] = False
    definition["taskDefinitionList"].pop()
    check("release defaults to preview", preview("release"))
    r = cli("release", "--apply", "true")
    check(
        "mock release reads back ONLINE",
        r.returncode == 0
        and json.loads(r.stdout)["releaseState"] == "ONLINE"
        and state["online"],
    )
    schedule = {
        "processDefinitionCode": 2,
        "crontab": "0 30 8 * * ? *",
        "timezoneId": "UTC",
        "startTime": "2035-01-01 00:00:00",
        "endTime": "2035-02-01 00:00:00",
        "releaseState": "OFFLINE",
    }
    check("schedule creation defaults to preview", preview("create-schedule", "--schedule", json.dumps(schedule)))
    r = cli("create-schedule", "--schedule", json.dumps(schedule), "--apply", "true")
    check(
        "mock creates requested schedule with custom cron and timezone",
        r.returncode == 0
        and state["schedule_created"]
        and json.loads(r.stdout)["timezoneId"] == "UTC",
    )
    before = len(calls)
    duplicate = cli("create-schedule", "--schedule", json.dumps(schedule))
    check(
        "duplicate schedule is rejected before POST",
        duplicate.returncode != 0 and all(m == "GET" for m, _ in calls[before:]),
    )
    before = len(calls)
    r = cli("online-schedule", "--id", "404")
    check(
        "unrelated schedule ID is rejected before POST",
        r.returncode != 0 and all(m == "GET" for m, _ in calls[before:]),
    )
    check("schedule enable defaults to preview", preview("online-schedule", "--id", "9"))
    r = cli("online-schedule", "--id", "9", "--apply", "true")
    check(
        "schedule online verifies readback",
        r.returncode == 0 and json.loads(r.stdout)["releaseState"] == "ONLINE",
    )
    check("schedule disable defaults to preview", preview("offline-schedule", "--id", "9"))
    state["no_write_effect"] = True
    r = cli("offline-schedule", "--id", "9", "--apply", "true")
    check(
        "schedule detects missing write effect",
        r.returncode != 0 and "readback mismatch" in r.stderr,
    )
    state["no_write_effect"] = False
    r = cli("offline-schedule", "--id", "9", "--apply", "true")
    check(
        "schedule offline verifies readback",
        r.returncode == 0 and json.loads(r.stdout)["releaseState"] == "OFFLINE",
    )
    before = len(calls)
    schedule["releaseState"] = "ONLINE"
    r = cli("create-schedule", "--schedule", json.dumps(schedule))
    check(
        "schedule rejects direct ONLINE creation before write",
        r.returncode != 0 and all(m == "GET" for m, _ in calls[before:]),
    )
    state["allow_writes"] = True
    state["online"] = True
    state["active"] = False
    before = len(calls)
    r = cli("start")
    check(
        "start defaults to preview",
        r.returncode == 0
        and json.loads(r.stdout)["dryRun"]
        and all(method == "GET" for method, _ in calls[before:]),
    )
    r = cli("start", "--apply", "true")
    check(
        "start submits once and keeps asynchronous correlation pending",
        r.returncode == 0
        and json.loads(r.stdout)["instanceCorrelation"] == "pending"
        and state["start_form"]["execType"] == ["START_PROCESS"],
    )
    before = len(calls)
    r = cli(
        "backfill",
        "--from",
        "2035-02-30 00:00:00",
        "--to",
        "2035-03-01 00:00:00",
        "--apply",
        "true",
    )
    check(
        "invalid backfill date is rejected before POST",
        r.returncode != 0 and all(method == "GET" for method, _ in calls[before:]),
    )
    r = cli(
        "backfill",
        "--from",
        "2035-01-01 00:00:00",
        "--to",
        "2035-01-02 00:00:00",
        "--global-param",
        "batch=20260101",
        "--global-param",
        "label=first=second",
        "--apply",
        "true",
    )
    check(
        "backfill submits explicit bounded window",
        r.returncode == 0
        and state["start_form"]["execType"] == ["COMPLEMENT_DATA"]
        and json.loads(state["start_form"]["scheduleTime"][0])["complementEndDate"]
        == "2035-01-02 00:00:00"
        and json.loads(state["start_form"]["startParams"][0])
        == {"batch": "20260101", "label": "first=second"},
    )
    before = len(calls)
    r = cli("instance-action", "--id", "6", "--action", "stop", "--apply", "true")
    check(
        "instance action rejects incompatible state before POST",
        r.returncode != 0 and all(method == "GET" for method, _ in calls[before:]),
    )
    r = cli(
        "instance-action", "--id", "6", "--action", "retry-failed", "--apply", "true"
    )
    check(
        "retry-failed reads target instance back",
        r.returncode == 0 and json.loads(r.stdout)["after"] == "SUBMITTED_SUCCESS",
    )
    env["DS_DEFAULT_UPLOAD_DIR"] = "hdfs://fixture/resources"
    fixture = p / "example.sql"
    fixture.write_bytes(b"SELECT 1;")
    r = cli("upload-resource", "--file", str(fixture))
    check(
        "upload previews checksum without POST",
        r.returncode == 0
        and json.loads(r.stdout)["dryRun"]
        and state["uploaded"] is None,
    )
    r = cli("upload-resource", "--file", str(fixture), "--apply", "true")
    check(
        "upload verifies bytes by API readback",
        r.returncode == 0 and json.loads(r.stdout)["verified"],
    )
    before = len(calls)
    r = cli("upload-resource", "--file", str(fixture), "--apply", "true")
    check(
        "upload does not overwrite existing resource",
        r.returncode != 0 and all(method == "GET" for method, _ in calls[before:]),
    )
    state["uploaded"] = None
    state["bad_download"] = True
    r = cli("upload-resource", "--file", str(fixture), "--apply", "true")
    check(
        "upload rejects content that fails readback checksum",
        r.returncode != 0 and "checksum" in r.stderr,
    )
    state["tracked_rows"] = [{"id": 8, "processDefinitionCode": 2, "state": "SUCCESS"}]
    state["numeric_trigger"] = True
    r = cli("start", "--apply", "true")
    check(
        "start correlates the exact trigger without rounding its ID",
        r.returncode == 0
        and json.loads(r.stdout)["triggerCode"] == "9223372036854775000"
        and json.loads(r.stdout)["instances"][0]["id"] == 8,
    )
    check_file = p / "check.json"
    check_file.write_text(
        json.dumps({"taskCode": "10", "output": "written_rows", "equals": "42"})
    )
    r = cli(
        "wait-run",
        "--id",
        "8",
        "--wait-seconds",
        "0",
        "--result-check",
        str(check_file),
    )
    check(
        "verified task output is not printed",
        r.returncode == 0
        and json.loads(r.stdout)["business"] == "passed"
        and "42" not in r.stdout,
    )
    r = cli(
        "wait-run",
        "--trigger",
        "9223372036854775000",
        "--expected-count",
        "2",
        "--wait-seconds",
        "0",
    )
    check(
        "backfill tracking stays pending when one expected run is missing",
        r.returncode == 2 and json.loads(r.stdout)["status"] == "pending",
    )
    check_file.write_text(
        json.dumps({"taskCode": "10", "output": "written_rows", "equals": "41"})
    )
    r = cli(
        "wait-run",
        "--id",
        "8",
        "--wait-seconds",
        "0",
        "--result-check",
        str(check_file),
    )
    check(
        "successful workflow with wrong business output fails verification",
        r.returncode == 1 and json.loads(r.stdout)["business"] == "failed",
    )
    state["tracked_state"] = "FAILURE"
    r = cli("wait-run", "--id", "8", "--wait-seconds", "0")
    check(
        "failed terminal state is reported as failure",
        r.returncode == 1 and json.loads(r.stdout)["status"] == "failed",
    )
    state["tracked_rows"] = [{"id": 8, "processDefinitionCode": 3, "state": "SUCCESS"}]
    r = cli(
        "wait-run",
        "--trigger",
        "9223372036854775000",
        "--expected-count",
        "1",
        "--wait-seconds",
        "0",
    )
    check(
        "trigger containing an unrelated workflow is rejected",
        r.returncode != 0 and "unrelated instances" in r.stderr,
    )
server.shutdown()
server.server_close()
result = cli("inspect")
check(
    "connection failure reports original service URL",
    result.returncode != 0 and base in result.stderr,
)
print("Total failures:", len(failures))
raise SystemExit(bool(failures))
