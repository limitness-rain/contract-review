"""Retrieve a review batch, create local review links, and check a lawyer's final delivery."""

import argparse
from collections import defaultdict
from hashlib import sha256
import json
from pathlib import Path
import re
import subprocess
import sys
from tempfile import NamedTemporaryFile, TemporaryDirectory
from unicodedata import normalize
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile, ZipFile

import review
import review_package as package
import review_publish
import review_risk
import sources

MATERIAL_ERRORS = (ValueError, OSError, KeyError, TypeError, BadZipFile, ParseError, subprocess.TimeoutExpired)


def write_report(path, report):
    review.write_new(path, json.dumps(report, ensure_ascii=False, indent=2) + "\n")


def file_hash(path):
    digest = sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def material_route(index):
    if index.get("annotation_urls"):
        return "existing"
    state = index.get("statuses", {}).get("initial")
    if state == "已完成":
        return "missing_completed"
    if index.get("annotation_cell"):
        return "invalid_annotation_link"
    attachments = index.get("attachments", {})
    if attachments.get("evaluation"):
        return "annotation_required"
    if attachments.get("original") and index.get("record_ids", {}).get("samples"):
        return "risk_confirmation_required"
    if state in {"未开始", "未初标", "未标注", "未完成", "待初标", "未进行", "进行中"}:
        return "pending_initial"
    return "unknown_initial"


def discover(contract_type, output, annotation_override=False):
    index = sources.resolve(contract_type, annotation_override)
    index["route"] = material_route(index)
    write_report(output, index)


def selected_link(candidates, override, description):
    if override:
        return override
    if len(candidates) != 1:
        detail = "没有链接" if not candidates else "有多个候选链接，请先确认批次或数据表"
        raise ValueError(f"{description}{detail}")
    return candidates[0]


def has_annotation_values(values):
    return any(review.value_of(values.get(field)).strip() for field in review.FIELDS)


def fetch_contracts(index_path, index, table, output, report):
    issues = report["issues"]
    evaluation = index["attachments"]["evaluation"]
    if not evaluation:
        issues.append("合同样本库的「用于评测的合同」没有附件，请补齐实际用于标注的合同原文。")
    if table:
        requested = {normalize("NFC", review.value_of(row.get(review.CONTRACT))) for row in table["rows"]}
        if any(not name.strip() for name in requested):
            issues.append("标注集存在空白的「合同附件名称」，请补齐后重新取件。")
            requested = {name for name in requested if name.strip()}
        declared = {normalize("NFC", item["name"]) for item in evaluation if item.get("name")}
        missing = sorted(requested - declared)
        if missing:
            report["missing_contracts"] = missing
            issues.append("标注集引用的合同未挂在「用于评测的合同」字段：" + "、".join(missing))
    if evaluation and report["route"] not in {"pending_initial", "unknown_initial"}:
        downloaded = sources.download(index_path, "evaluation", output)
        report["contracts"] = downloaded["files"]
        if downloaded["failures"]:
            report["failed_attachments"] = downloaded["failures"]
            issues.extend(f"合同附件「{item['name']}」下载失败：{item['reason']}" for item in downloaded["failures"])
        if table:
            report["without_annotations"] = [item["name"] for item in downloaded["files"]
                                             if normalize("NFC", item["name"]) not in requested]


def finish_fetch(output, report):
    report.setdefault("status", "failed" if report["issues"] else "ready")
    path = output / "取件结果.json"
    write_report(path, report)
    if report.get("next_step"):
        print(report["next_step"], file=sys.stderr)
    elif report["status"] == "failed":
        state = report.get("initial_status") or "未确认"
        print(f"取件失败｜{report['contract_type']}｜初标状态：{state}", file=sys.stderr)
        for issue in report["issues"]:
            print(f"- {issue}", file=sys.stderr)
        print("材料补齐或授权恢复后请重新取件；当前不能生成初始 ZIP。", file=sys.stderr)
    print(path)
    return report


def fetch(args):
    index = review.read_data(args.index)
    route = material_route(index) if not args.annotation else "existing"
    output = args.out.resolve()
    output.mkdir(parents=True, exist_ok=False)
    report = {"contract_type":index["contract_type"], "initial_status":index["statuses"]["initial"],
              "route":route, "record_ids":index["record_ids"], "table_urls":index.get("table_urls", {}), "issues":[]}
    attachments = index["attachments"]
    if route in {"annotation_required", "risk_confirmation_required"}:
        report["attachment_names"] = {
            version: [item["name"] for item in attachments[version]] for version in ("original", "evaluation")
        }
        if route == "annotation_required":
            report["status"] = "needs_annotation"
            report["issues"].append("已有用于评测的合同，尚无标注集。")
            report["next_step"] = "请先对现有评测合同完成标注，将标注集挂到「计划表 v07」的「标注和评测集」，再重新取件。"
        else:
            report["status"] = "needs_confirmation"
            report["issues"].append("只有合同样本，尚无标注集和用于评测的合同。")
            report["next_step"] = "请确认是否根据本批合同样本开始双立场风险预埋。"
        return finish_fetch(output, report)
    stage = {"missing_completed":"计划表显示初标已完成，但「标注和评测集」没有可用链接。请补本批标注集链接或文件。",
             "invalid_annotation_link":"「标注和评测集」有内容，但没有可读取的链接。请核对本批标注集入口。",
             "pending_initial":"当前批次尚无标注集，计划表初标未完成。请在初标完成并挂上标注集后重试，或提供本批已有的标注集。",
             "unknown_initial":"未找到标注集链接，且初标状态无法确认。请核对计划表「初标状态」和「标注和评测集」。"}
    table = None
    if route in stage:
        report["issues"].append(stage[route])
    else:
        target = None
        try:
            target = selected_link(index["annotation_urls"], args.annotation, "计划表标注集")
            candidate = sources.read_base_table(target, scratch_dir=output)
            missing = set(review.FIELDS) - set(candidate["fields"])
            if missing:
                raise ValueError("未读到完整标注集，缺列 " + "、".join(sorted(missing)))
            populated = [row for row in candidate["rows"] if has_annotation_values(row)]
            if not populated:
                raise ValueError("标注集没有非空记录")
            table = {**candidate, "rows":populated}
            report["empty_annotation_records"] = len(candidate["rows"]) - len(populated)
            write_report(output / "标注来源.json", table)
            report["annotations"] = str(output / "标注来源.json")
        except MATERIAL_ERRORS as exc:
            report["route"] = "missing_completed" if report["initial_status"] == "已完成" else "materials_needed"
            report["issues"].append(f"标注集入口 {target or index['annotation_urls']}：{exc}")
    try:
        fetch_contracts(args.index, index, table, output, report)
    except MATERIAL_ERRORS as exc:
        report["issues"].append(f"读取合同样本库附件失败：{exc}")
    if route == "existing":
        rule_urls = index.get("rule_urls", {})
        if args.annotation and not index["annotation_urls"] and not index["record_ids"].get("tasks"):
            if not (args.rule and args.other_rule):
                try:
                    rule_urls = sources.task_rule_links(sources.class_record("tasks", index["contract_type"]))
                except MATERIAL_ERRORS as exc:
                    report["issues"].append(f"读取任务管理表正式规则失败：{exc}")
        for slot, override in zip(sources.RULE_SLOTS, (args.rule, args.other_rule)):
            urls = rule_urls.get(slot, [])
            if not urls and not override:
                report["issues"].append(f"任务管理表缺正式规则链接：{slot}")
                continue
            target = None
            try:
                target = selected_link(urls, override, slot)
                rules = sources.rule_records(sources.read_base_table(target, scratch_dir=output))
                dest = output / f"{slot}.json"
                write_report(dest, rules)
                report.setdefault("rules", []).append(str(dest))
            except MATERIAL_ERRORS as exc:
                report["issues"].append(f"{slot} {target or urls}：{exc}")
    if table:
        report["route"] = "materials_needed" if report["issues"] else "type_check_required"
    return finish_fetch(output, report)


def collect(args):
    output = args.out.resolve()
    output.mkdir(parents=True, exist_ok=False)
    index = output / "材料索引.json"
    try:
        discover(args.type, index, bool(args.annotation))
    except MATERIAL_ERRORS as exc:
        finish_fetch(output / "取件", {"contract_type":args.type, "initial_status":None,
                                        "route":"discovery_failed", "issues":[str(exc)]})
        return 1
    receipt = fetch(argparse.Namespace(index=index, out=output / "取件", annotation=args.annotation,
                                       rule=args.rule, other_rule=args.other_rule))
    if receipt["status"] != "ready":
        return 1
    checks = [{"path":item["local_path"], "name":item["name"], "sha256":item["sha256"],
               "file_token":item["file_token"], "match":None, "reason":""} for item in receipt["contracts"]]
    path = output / "类型核验模板.json"
    write_report(path, {"contract_type":args.type, "contracts":checks})
    print(path)


def rule_set(paths):
    by_key = {}
    ids = set()
    for path in paths:
        payload = review.read_data(path)
        for row in payload["rules"] if isinstance(payload, dict) else payload:
            key = row["name"], row["stance"]
            if any(not isinstance(row.get(field), str) or not row[field].strip() for field in ("name", "stance", "level", "logic")):
                raise ValueError(f"正式规则缺少完整原值：{key}")
            previous = by_key.get(key)
            if previous:
                if any(row[field] != previous[field] for field in ("level", "logic")):
                    raise ValueError(f"正式规则有多个不同版本：{key}")
                continue
            item = dict(row)
            if isinstance(payload, dict) and payload.get("source"):
                item.setdefault("source", payload["source"])
            if item["id"] in ids:
                raise ValueError(f"不同正式规则使用同一 ID：{item['id']}")
            ids.add(item["id"])
            by_key[key] = item
    if not by_key:
        raise ValueError("未提供正式规则")
    return by_key


def contract_paths(checks, contract_type):
    if checks["contract_type"] != contract_type:
        raise ValueError("合同类型核验记录与当前批次不一致")
    results = []
    for i, item in enumerate(checks["contracts"], 1):
        name, path = item["name"], Path(item["path"])
        if item.get("match") is not True or not item.get("reason", "").strip():
            raise ValueError(f"{name} 未确认属于「{contract_type}」：{item.get('reason', '缺少类型核验依据')}。本批未生成初始 ZIP")
        if package.digest(path.read_bytes()) != item["sha256"]:
            raise ValueError(f"{name} 的文件内容与类型核验时不同")
        extension = word_extension(path)
        try:
            if extension == ".doc":
                contract = {"id":f"C{i}", "name":name, "source_sha256":item["sha256"],
                            "blocks":run_intake({"legacy_word_path":str(path)})}
            else:
                contract = sources.docx_contract(path, f"C{i}", name, intake=True)
        except MATERIAL_ERRORS as error:
            raise ValueError(f"{name}：{error}") from error
        source_name = str(Path(name).with_suffix(extension))
        if source_name != name:
            contract["source_name"] = source_name
        if not contract["blocks"]:
            raise ValueError(f"{name} 缺少可定位的正文")
        results.append((contract, path, item))
    return results


def annotation_fields(paths):
    for index, path in enumerate(paths, 1):
        is_excel = path.suffix.lower() == ".xlsx"
        try:
            records = review.read_xlsx(path) if is_excel else review.imported_rows(path)
            for identifier, values in records:
                if not has_annotation_values(values):
                    continue
                suffix = f"-表{index}" if is_excel and len(paths) > 1 else ""
                rid = identifier + suffix
                if not set(review.FIELDS) <= values.keys():
                    raise ValueError(f"{rid} 缺少标准标注字段")
                yield path, rid, {field:review.value_of(values[field]) for field in review.FIELDS}
        except (*MATERIAL_ERRORS, StopIteration) as error:
            raise ValueError(f"{path.name}：{error or '无法读取标注工作表'}") from error


def annotation_rule(rules, fields, where):
    key = fields[review.RISK], fields[review.STANCE]
    if not all(part.strip() for part in key):
        return None
    if key not in rules:
        rules[key] = {"id":f"R{len(rules)+1}", "name":key[0], "stance":key[1], "level":"", "logic":""}
    rule = rules[key]
    for field in (review.LEVEL, review.LOGIC):
        value, attr = fields[field], review.RULE_FIELDS[field]
        if value.strip():
            if rule[attr] and rule[attr] != value:
                raise ValueError(f"{where} 的同名同立场规则原值冲突：{key[0]}／{key[1]}（{field}）")
            rule[attr] = value
    return rule


def annotation_rows(paths, contracts, rule_keys, *, derive_rules=False):
    rows = []
    for path, rid, fields in annotation_fields(paths):
        where = f"{path.name} {rid}"
        contract = contracts.get(normalize("NFC", fields[review.CONTRACT]))
        if not contract:
            raise ValueError(f"{where} 指向未核验的合同版本：{fields[review.CONTRACT]}")
        key = fields[review.RISK], fields[review.STANCE]
        rule = annotation_rule(rule_keys, fields, where) if derive_rules else rule_keys.get(key)
        if not rule and not derive_rules:
            raise ValueError(f"{where} 无法唯一对应正式规则：{key[0]}／{key[1]}")
        scope = "slice" if fields[review.CLAUSE].strip() else "full_missing"
        invalid_missing = (fields[review.REL] != "否" or
                           (fields[review.HIT] not in {"是", "否"} and
                            (fields[review.CLAUSE_TYPE] or fields[review.EVIDENCE].strip())))
        if scope == "full_missing" and invalid_missing:
            raise ValueError(f"{where} 不能作为无主条款的合同级记录")
        rows.append({"id":rid, "contract_id":contract["id"], "rule_id":rule["id"] if rule else "",
                     "fields":fields, "scope":scope})
    if not rows:
        raise ValueError("标注集没有可复核的记录")
    review.index_records(rows, "标注行")
    return rows


def local_files(inputs):
    extensions = {".doc", ".docx", ".xlsx"}
    files = {}
    for source in inputs:
        path = source.resolve(strict=True)
        if path.is_dir():
            candidates = (item for item in sorted(path.rglob("*"))
                          if item.suffix.lower() in extensions and not item.is_symlink()
                          and not any(part.startswith((".", "~$")) for part in item.relative_to(path).parts)
                          and item.is_file())
        elif path.is_file() and path.suffix.lower() in extensions and not path.name.startswith("~$"):
            candidates = (path,)
        else:
            raise ValueError(f"请提供文件夹、合同 DOC／DOCX 或标注集 XLSX：{source}")
        for candidate in candidates:
            files[candidate] = None
    return list(files)


def word_extension(path):
    with path.open("rb") as stream:
        if stream.read(8) == b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1":
            return ".doc"
    return path.suffix.lower()


def word_key(name):
    return normalize("NFC", str(Path(name).with_suffix(Path(name).suffix.lower())))


def index_local_inputs(args):
    files = local_files(args.inputs)
    docs = defaultdict(list)
    workbooks = {}
    for path in files:
        if path.suffix.lower() in {".doc", ".docx"}:
            docs[word_key(path.with_suffix(word_extension(path)).name)].append(path)
        else:
            workbooks.setdefault(file_hash(path), path)
    if not docs or not workbooks:
        raise ValueError("本地材料须包含实际用于标注的合同 DOC／DOCX 和标注集 XLSX。")
    names = {}
    for path in workbooks.values():
        found = False
        for _, rid, fields in annotation_fields([path]):
            found = True
            name = fields[review.CONTRACT]
            if not name.strip():
                raise ValueError(f"{path.name} {rid} 的合同附件名称为空。")
            key = word_key(name)
            if names.setdefault(key, name) != name:
                raise ValueError(f"{path.name} {rid} 的合同附件名称与其他行写法不一致：{name}")
        if not found:
            raise ValueError(f"{path.name} 没有可复核的标注记录。")
    alternatives = {key:key+"x" for key in names if key.endswith(".doc") and key not in docs
                    and key+"x" in docs and key+"x" not in names}
    missing = [name for key, name in names.items() if key not in docs and key not in alternatives]
    if missing:
        raise ValueError("缺少标注集引用的合同 Word：" + "、".join(missing))
    if alternatives and not args.confirm_converted:
        pairs = "；".join(f"{names[key]} → {', '.join(p.name for p in docs[alternate])}"
                          for key, alternate in alternatives.items())
        raise ValueError("发现同主文件名的转存候选，请先核对版本并征得用户确认：" + pairs)
    contracts = []
    used_keys = set()
    for key, name in names.items():
        actual = alternatives.get(key, key)
        paths = docs[actual]
        used_keys.add(actual)
        hashes = {file_hash(path) for path in paths}
        if len(hashes) != 1:
            raise ValueError(f"有同名异版的合同，请指定实际用于标注的一份：{name}\n" + "\n".join(map(str, paths)))
        contracts.append({"path":str(paths[0]), "name":name, "sha256":hashes.pop(),
                          "match":None, "reason":""})
    write_report(args.out, {"contract_type":args.type, "source":"local", "contracts":contracts,
                           "annotations":[{"path":str(path), "sha256":checksum}
                                          for checksum, path in workbooks.items()],
                           "unreferenced_contracts":[str(path) for key, paths in docs.items()
                                                     if key not in used_keys for path in paths]})
    print(args.out.resolve())


def local_annotations(path, contract_type, type_check):
    selected = review.read_data(path)
    if selected.get("source") != "local" or selected.get("contract_type") != contract_type:
        raise ValueError("本地材料清单与当前合同类型不一致。")
    indexed = {(item["path"], item["name"], item["sha256"]) for item in selected["contracts"]}
    checked = {(str(Path(item["path"]).resolve()), item["name"], item["sha256"]) for item in type_check["contracts"]}
    if checked != indexed or len(type_check["contracts"]) != len(selected["contracts"]):
        raise ValueError("类型核验须覆盖本地材料清单中的全部合同及对应文件哈希。")
    paths = []
    for item in selected["annotations"]:
        workbook = Path(item["path"])
        if file_hash(workbook) != item["sha256"]:
            raise ValueError(f"{workbook.name} 的内容已变化，请重新核对本地材料。")
        paths.append(workbook)
    return paths


def review_tool_path():
    root = Path(__file__).resolve().parent.parent
    filename = "合同复核工具.html"
    tool = root / "assets" / filename if (root / "SKILL.md").is_file() else root / filename
    if not tool.is_file():
        raise ValueError(f"找不到固定工具：{tool}。请恢复开发文件或重新安装 Skill。")
    return tool


def run_intake(data):
    result = subprocess.run(["node", str(Path(__file__).with_name("workflow-intake.cjs"))],
                            input=json.dumps(data, ensure_ascii=False), capture_output=True,
                            encoding="utf-8", timeout=120, check=False)
    if result.returncode:
        raise ValueError(result.stderr.strip() or "合同与标注切片未能对应")
    return json.loads(result.stdout)


def prepare(args):
    if args.zip.suffix.lower() != ".zip" or args.zip.exists():
        raise ValueError("请为初始包指定尚不存在的 .zip 输出文件")
    tool = review_tool_path()
    type_check = review.read_data(args.type_check)
    if args.local_inputs:
        if args.annotations:
            raise ValueError("使用本地材料清单时，标注集随清单读取。")
        args.annotations = local_annotations(args.local_inputs, args.type, type_check)
    elif args.materials:
        if args.annotations or args.rules:
            raise ValueError("使用取件结果时，原标注集和正式规则从取件结果读取。")
        materials = review.read_data(args.materials)
        if (materials["contract_type"] != args.type or materials["route"] != "type_check_required"
                or materials.get("issues")):
            reasons = "\n".join(materials.get("issues") or [])
            raise ValueError("取件结果仍有缺项或与本合同类型不符，请先核对材料。"+("\n"+reasons if reasons else ""))
        fetched = {(str(Path(item["local_path"]).resolve()), item["name"], item["sha256"], item["file_token"])
                   for item in materials["contracts"]}
        reviewed = {(str(Path(item["path"]).resolve()), item["name"], item["sha256"], item.get("file_token"))
                    for item in type_check["contracts"]}
        if fetched != reviewed or len(type_check["contracts"]) != len(materials["contracts"]):
            raise ValueError("类型核验须包含本次取件的全部评测合同及对应附件标识、名称和哈希。")
        args.annotations = [Path(materials["annotations"])]
        args.rules = [Path(path) for path in materials["rules"]]
    derive_rules = bool(args.local_inputs and not args.rules)
    if not args.annotations or (not args.rules and not derive_rules):
        raise ValueError("请提供取件结果，或同时提供原标注集和正式规则。")
    checks = contract_paths(type_check, args.type)
    contracts = {normalize("NFC", c["name"]):c for c, _, _ in checks}
    if not contracts or len(contracts) != len(checks) or (args.paired and len(contracts) != 2):
        raise ValueError("合同文件名须唯一；双版本须提供两份已核验合同")
    rules = {} if derive_rules else rule_set(args.rules)
    rows = annotation_rows(args.annotations, contracts, rules, derive_rules=derive_rules)
    annotated = {row["contract_id"] for row in rows}
    if args.paired and any(contract["id"] not in annotated for contract in contracts.values()):
        raise ValueError("双版本同时复核要求两份合同都已有标注")
    project = run_intake({"fields":review.FIELDS, "contracts":list(contracts.values()),
                          "rows":rows, "paired":args.paired, "diagnose_layout":True})
    repairs = project.pop("layout_repairs")
    layout_checks = project.pop("layout_checks")
    plan = {"contract_type":args.type,
            "contracts":[{"name":contract["name"],"sha256":item["sha256"]} for contract, _, item in checks],
            "annotations":[{"name":path.name,"sha256":file_hash(path)} for path in args.annotations],
            "repairs":repairs}
    if args.layout_preview:
        write_report(args.layout_preview, plan)
        print(args.layout_preview.resolve())
        return
    if args.approved_layout:
        if review.read_data(args.approved_layout) != plan:
            raise ValueError("当前材料或校正项与已确认预览不一致，请重新诊断并确认。")
    elif repairs:
        raise ValueError("切片排版存在可校正项。请用 --layout-preview 生成核对清单，取得用户同意后再用 --approved-layout 建包。")
    project.pop("paired")
    title = args.type + (" · 双版本复核" if args.paired else "")
    project.update(title=title, contract_type=args.type, stage="student", rules=list(rules.values()),
                   type_checks=[{k:item[k] for k in ("name", "sha256", "reason", "file_token") if k in item}
                                for _, _, item in checks])
    if derive_rules:
        project["semantic_checks"] = [{"check":"建包来源", "blocking":False,
                                       "message":"规则字段取自本地标注集，独立正式规则及漏标覆盖仍需核验。"}]
    else:
        project["formal_rule_sources"] = [{"name":path.name, "sha256":package.digest(path.read_bytes())}
                                          for path in args.rules]
    if args.coverage:
        coverage = review.read_data(args.coverage)
        project.update(paths=coverage["paths"], applicability=coverage.get("applicability", {}))
    if layout_checks:
        project.setdefault("semantic_checks", []).extend(layout_checks)
    documents = [("实际用于标注的合同", path, contract.get("source_name", contract["name"]))
                 for contract, path, _ in checks]
    supporting = [("原标注集", path, path.name) for path in args.annotations] + [
        ("正式规则", path, path.name) for path in args.rules or []]
    if args.coverage:
        supporting.append(("规则覆盖清单", args.coverage, args.coverage.name))
    package.seed_project(project, review.index_records(project["contracts"], "合同"),
                         review.index_records(project["rules"], "正式规则"), args.zip, documents+supporting,
                         source="、".join(path.name for path in args.annotations),
                         source_extensions={path:Path(name).suffix for _, path, name in documents})
    print(tool)
    print(args.zip.resolve())


def receive(args):
    incoming = package.read_package(args.zip)
    stage = incoming.project["stage"]
    if args.stage and args.stage != stage:
        raise ValueError(f"需要 {args.stage} 阶段的 ZIP，当前包处于 {stage} 阶段")
    if stage == "final" and args.out is None:
        raise ValueError("接收律师终版时请用 --out 指定 Excel 和预检报告的输出目录。")
    tool = review_tool_path()
    if stage == "final":
        args.out.mkdir(parents=True, exist_ok=False)
    print(tool, flush=True)
    print(args.zip.resolve())
    print(f"阶段：{stage}")
    if stage == "final":
        report, workbook = args.out / "预检.json", args.out / "标注集.xlsx"
        result = preflight(argparse.Namespace(zip=args.zip, coverage=args.coverage, rules=args.rules,
                                             semantic=args.semantic, excel=None, export=workbook, out=report))
        if workbook.is_file():
            print(workbook.resolve())
        return result


def check_embedded_sources(zip_path, incoming, rows, add):
    project = incoming.project
    manifest = incoming.manifest
    by_contract = defaultdict(list)
    for row in rows:
        by_contract[row["contract_id"]].append(row)
    by_identity = {(item["sha256"], item["name"]):item for item in manifest["sources"]}
    checks = []
    entries = []
    with ZipFile(zip_path) as archive, TemporaryDirectory() as temporary:
        for contract in project["contracts"]:
            source = by_identity.get((contract.get("source_sha256"), contract.get("source_name", contract["name"])))
            extension = Path(source["entry"]).suffix.lower() if source else ""
            if extension not in {".doc", ".docx"}:
                add(review.CONTRACT, "终版 ZIP 未携带文件名和哈希均与标注版本相符的 Word。",
                    contract=contract["name"], blocking=True)
                continue
            destination = Path(temporary) / ("合同" + extension)
            destination.write_bytes(archive.read(source["entry"]))
            fields = [(row["id"], field, row["fields"].get(field, ""))
                      for row in by_contract[contract["id"]] for field in (review.CLAUSE, review.ASSOCIATED)]
            fields = [item for item in fields if item[2].strip()]
            if fields:
                clauses = list(dict.fromkeys(clause for _, _, clause in fields))
                adjustments = contract.get("intake_layout")
                new_layout = any(edit["kind"] in {"line-break", "numbering"} for edit in (adjustments or ()))
                if extension == ".doc":
                    blocks = run_intake({"legacy_word_path":str(destination)})
                else:
                    blocks = sources.docx_contract(destination, intake=True)["blocks"]
                    recorded = contract.get("blocks") or []
                    if not new_layout and [block["text"] for block in blocks] != [block["text"] for block in recorded]:
                        blocks = sources.docx_contract(destination)["blocks"]
                checks.append({"blocks":blocks, "clauses":clauses, "intake_layout":adjustments})
                entries.append(fields)
        if checks:
            results = run_intake({"check_clauses":True, "contracts":checks})
            for check, fields, counts in zip(checks, entries, results):
                matches = dict(zip(check["clauses"], counts))
                for row_id, field, clause in fields:
                    if matches[clause] != 1:
                        add(field, "无法在随包 Word 的完整段落、整表或表格整行唯一定位。",
                            row_id=row_id, blocking=True)

        rule_sources = project.get("formal_rule_sources") or []
        if not rule_sources:
            return False
        paths = []
        for count, ref in enumerate(rule_sources):
            candidate = by_identity.get((ref["sha256"], ref["name"]))
            if not candidate:
                add("正式规则来源", f"缺少正式规则原值附件 {ref['name']} 或哈希不符。", blocking=True)
                return False
            path = Path(temporary) / f"rule-{count}.json"
            path.write_bytes(archive.read(candidate["entry"]))
            paths.append(path)
        rule_keys = rule_set(paths)
        compare_formal_rules(rows, rule_keys, add)
        return True


def compare_formal_rules(rows, keys, add):
    for row in rows:
        fields = row["fields"]
        rule = keys.get((fields.get(review.RISK), fields.get(review.STANCE)))
        if not rule:
            add(f"{review.RISK}／{review.STANCE}", "未在独立正式规则源找到同名同立场规则。",
                row_id=row["id"], blocking=True)
        else:
            for field, key in review.RULE_FIELDS.items():
                if fields.get(field) != review.same_text(rule[key]):
                    add(field, "与独立正式规则原值不一致。", row_id=row["id"],
                        expected=rule[key], blocking=True)


def compare_workbook(path, rows, add):
    actual = list(review.read_xlsx(path, require_annotation_sheet=True))
    if len(actual) != len(rows):
        add("记录数", f"Excel 有 {len(actual)} 条，终版 ZIP 应导出 {len(rows)} 条。", blocking=True)
    for (rid, fields), row in zip(actual, rows):
        line = int(rid[4:])
        if list(fields) != list(review.FIELDS):
            add("列名及顺序", "工作表应按规定顺序保留 15 列。", line=line, blocking=True)
            break
    for (rid, fields), row in zip(actual, rows):
        line = int(rid[4:])
        for field in review.FIELDS:
            expected = review.same_text(row["fields"][field])
            if fields.get(field) != expected:
                add(field, "Excel 值与律师终版 ZIP 不一致。", row_id=row["id"], line=line,
                    value=fields.get(field), expected=expected, blocking=True)


def preflight(args):
    try:
        incoming = package.read_package(args.zip)
    except MATERIAL_ERRORS as exc:
        write_report(args.out, {"status":"blocked", "blocking":1,
                                "issues":[{"field":"ZIP 与版本同步", "reason":str(exc), "blocking":True}]})
        return 1
    project = incoming.project
    if project["stage"] != "final":
        raise ValueError("预检需要律师终版 ZIP")
    if args.coverage:
        coverage = review.read_data(args.coverage)
        project = {**project, "paths":coverage["paths"], "applicability":coverage.get("applicability", {})}
    rows = package.workbook_rows(project)
    index = review.index_records(project["rows"], "标注行")
    row_lines = {row["id"]:line for line, row in enumerate(rows, 2)}
    issues = []

    def add(field, reason, row_id=None, line=None, contract=None, value=None, expected=None, blocking=False):
        fields = index.get(row_id, {}).get("fields", {})
        issues.append({"contract":contract or fields.get(review.CONTRACT), "excel_row":line or row_lines.get(row_id),
                       "source_row":row_id, "field":field, "value":fields.get(field) if value is None else value,
                       "expected":expected, "reason":reason, "blocking":blocking})

    contracts = review.index_records(project["contracts"], "合同")
    rules = review.index_records(project["rules"], "正式规则")
    for issue in review.validate(project, contracts, rules, final=True,
                                 review_card_types=incoming.manifest.get("review_card_types") is True):
        identity = contracts.get(issue.get("contract_id"), {})
        add(issue.get("field") or issue["check"], issue["message"], row_id=issue["row_id"],
            contract=identity.get("name"), expected=issue.get("expected"), blocking=issue["blocking"])
    for row in rows:
        if not row["fields"].get(review.LEVEL, "").strip():
            add(review.LEVEL, "风险等级为空，正式发布前须核对专家规则。", row_id=row["id"], blocking=True)
    active_rows = [row for row in project["rows"] if not row.get("replaced_by")]
    independent_rules = check_embedded_sources(args.zip, incoming, active_rows, add)
    if args.rules:
        compare_formal_rules(active_rows, rule_set(args.rules), add)
        independent_rules = True
    if args.excel:
        try:
            compare_workbook(args.excel, rows, add)
        except MATERIAL_ERRORS as exc:
            add("工作表格式", str(exc), blocking=True)
    else:
        add("标注集 Excel", "本次从律师终版重导时，以回放后的全部可导出记录为基线。")
    row_set = set(index)
    pending = ["全文、适用前提、触发、排除及证据支持性"]
    if args.semantic:
        semantic = review.read_data(args.semantic)
        if semantic["package_id"] != incoming.manifest["package_id"]:
            raise ValueError("人工或 Codex 全文核验记录与律师终版 ZIP 不一致")
        assessed = semantic["reviewed_rows"]
        if not isinstance(assessed, dict) or any(rid not in row_set or not isinstance(reason, str) or not reason.strip()
                                                for rid, reason in assessed.items()):
            raise ValueError("全文核验清单含未知记录或没有核对依据")
        if set(assessed) == row_set:
            pending.clear()
        for issue in semantic.get("issues", []):
            if issue["row_id"] not in row_set:
                raise ValueError("全文核验问题指向未知标注行")
            add(issue["field"], issue["reason"], row_id=issue["row_id"], blocking=issue.get("blocking", True))
    if not project.get("paths") or any(c["id"] not in {p["contract_id"] for p in project["paths"]}
                                       for c in project["contracts"]):
        pending.append("逐合同、适用规则及立场的覆盖路径")
    if not independent_rules:
        pending.append("从独立正式规则核原值")
    blocking = sum(issue["blocking"] for issue in issues)
    if args.export and not blocking:
        args.export.parent.mkdir(parents=True, exist_ok=True)
        review.xlsx(args.export, list(review.FIELDS), [[row["fields"][field] for field in review.FIELDS] for row in rows])
        compare_workbook(args.export, rows, add)
        blocking = sum(issue["blocking"] for issue in issues)
    workbook = args.export if args.export and args.export.is_file() else args.excel
    report = {"status":"blocked" if blocking else "pending_review" if pending else "ready",
              "package_id":incoming.manifest["package_id"], "export_rows":len(rows),
              "zip_sha256":file_hash(args.zip), "excel_sha256":file_hash(workbook) if workbook else None,
              "columns":len(review.FIELDS), "blocking":blocking, "pending":pending, "issues":issues}
    write_report(args.out, report)
    print(f"{report['status']} · {len(rows)} 条 × {len(review.FIELDS)} 列 · {args.out}")
    return 1 if blocking else 0


def publish(args):
    incoming = package.read_package(args.zip)
    if incoming.project["stage"] != "final":
        raise ValueError("只可从律师终版 ZIP 提交飞书。")
    rows = package.workbook_rows(incoming.project)
    report = review.read_data(args.report)
    if (report.get("status") != "ready" or report.get("blocking") != 0 or report.get("pending")
            or report.get("package_id") != incoming.manifest["package_id"]
            or report.get("zip_sha256") != file_hash(args.zip)
            or report.get("excel_sha256") != file_hash(args.excel)):
        raise ValueError("需要对应这份终版 ZIP 和 Excel 的 ready 预检报告。")
    problems = []
    compare_workbook(args.excel, rows, lambda field, reason, **details: problems.append(f"{field}：{reason}"))
    if problems or not rows:
        raise ValueError(problems[0] if problems else "Excel 没有可提交的标注。")
    return review_publish.deliver(args, rows, report["package_id"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    risk_commands = review_risk.add_commands(commands)
    scan = commands.add_parser("discover", help="用已授权的飞书 CLI 定位合同类型、状态和来源")
    scan.add_argument("--type", required=True)
    scan.add_argument("--out", type=Path, required=True)
    pull = commands.add_parser("fetch", help="读取标注和正式规则 Base、下载相应样本")
    pull.add_argument("--index", type=Path, required=True)
    pull.add_argument("--annotation")
    pull.add_argument("--rule")
    pull.add_argument("--other-rule")
    pull.add_argument("--out", type=Path, required=True)
    collect_materials = commands.add_parser("collect", help="用合同类型取件并生成类型核验模板")
    collect_materials.add_argument("--type", required=True)
    collect_materials.add_argument("--out", type=Path, required=True)
    collect_materials.add_argument("--annotation")
    collect_materials.add_argument("--rule")
    collect_materials.add_argument("--other-rule")
    local = commands.add_parser("local-inputs", help="从用户提供的文件夹或文件识别合同和标注集，生成核验模板")
    local.add_argument("inputs", type=Path, nargs="+", metavar="文件或文件夹")
    local.add_argument("--type", required=True)
    local.add_argument("--out", type=Path, required=True)
    local.add_argument("--confirm-converted", action="store_true", help="用户已确认使用同主文件名的 DOCX 转存件")
    create = commands.add_parser("prepare", help="以已核验合同和标注生成初始 ZIP")
    create.add_argument("--type", required=True)
    create.add_argument("--type-check", type=Path, required=True)
    input_source = create.add_mutually_exclusive_group()
    input_source.add_argument("--materials", type=Path)
    input_source.add_argument("--local-inputs", type=Path)
    create.add_argument("--annotations", type=Path, action="append")
    create.add_argument("--rules", type=Path, action="append")
    create.add_argument("--coverage", type=Path)
    create.add_argument("--paired", action="store_true")
    create.add_argument("--zip", type=Path, required=True)
    layout = create.add_mutually_exclusive_group()
    layout.add_argument("--layout-preview", type=Path, help="生成排版校正清单，保留本次建包输出位置")
    layout.add_argument("--approved-layout", type=Path, help="按用户已确认的排版校正清单生成初始 ZIP")
    receive_package = commands.add_parser("receive", help="核验 ZIP 阶段并返回固定工具路径，律师终版另导出 Excel 和预检")
    receive_package.add_argument("--zip", type=Path, required=True)
    receive_package.add_argument("--out", type=Path, help="律师终版 Excel 和预检报告的输出目录")
    receive_package.add_argument("--stage", choices=("student", "lawyer", "final"))
    receive_package.add_argument("--coverage", type=Path)
    receive_package.add_argument("--rules", type=Path, action="append")
    receive_package.add_argument("--semantic", type=Path)
    check = commands.add_parser("preflight", help="从律师终版 ZIP 检查字段、来源及 Excel，对外写入前留报告")
    check.add_argument("--zip", type=Path, required=True)
    check.add_argument("--excel", type=Path)
    check.add_argument("--rules", type=Path, action="append")
    check.add_argument("--coverage", type=Path)
    check.add_argument("--semantic", type=Path)
    check.add_argument("--export", type=Path)
    check.add_argument("--out", type=Path, required=True)
    upload = commands.add_parser("publish", help="预览或确认后提交终版 Excel 到指定飞书数据表")
    upload.add_argument("--zip", type=Path, required=True)
    upload.add_argument("--excel", type=Path, required=True)
    upload.add_argument("--report", type=Path, required=True)
    upload.add_argument("--target", required=True, help="具体数据表链接；创建新表时提供 Base 链接")
    upload.add_argument("--new-table", help="在目标 Base 新建此名称的数据表")
    upload.add_argument("--confirm", action="store_true", help="用户已明确确认本次目标与写入方式")
    upload.add_argument("--out", type=Path, required=True, help="保存飞书写入回执或只读预览")
    args = parser.parse_args()
    if args.command in risk_commands:
        return risk_commands[args.command](args) or 0
    if args.command == "discover":
        discover(args.type, args.out)
        return 0
    if args.command == "fetch":
        return int(fetch(args)["status"] != "ready")
    return {"collect":collect, "local-inputs":index_local_inputs, "prepare":prepare, "receive":receive,
            "preflight":preflight, "publish":publish}[args.command](args) or 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except MATERIAL_ERRORS as error:
        sys.exit(str(error))
