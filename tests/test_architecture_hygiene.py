import ast
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = ROOT / "src"
MODELS_DIR = ROOT / "models"
TESTDATA_DIR = ROOT / "testdata"

ALLOWED_INSTANCES = {"C000", "O0000", "SK-0000"}

ALLOWED_CHINESE_SUBSTRINGS = (
    "请问",
    "未找到",
    "不支持",
    "澄清",
    "歧义",
    "无效",
    "过期",
    "超出",
    "权限",
    "必须",
    "不能",
    "无法",
    "请指定",
    "请选择",
    "模型",
    "工具",
    "问数",
    "按",
    "每个",
)


def _extract_forbidden_instances() -> set[str]:
    instances = {"香港", "华南", "上海", "北京", "深圳", "广州"}
    id_pattern = re.compile(r"\b(?:SK-\d+|PTY-\d+(?:-OLD)?|C\d{3,}|O\d{4,}|INV-\d+)\b")

    if TESTDATA_DIR.exists():
        for path in TESTDATA_DIR.rglob("*"):
            if path.suffix in {".json", ".yaml", ".yml", ".sql", ".csv"} and path.is_file():
                text = path.read_text(encoding="utf-8", errors="ignore")
                instances.update(id_pattern.findall(text))

    return instances - ALLOWED_INSTANCES


def _iter_non_docstring_strings(py_file: Path):
    """遍历 Python 文件中所有非 docstring 的字符串字面量"""
    source = py_file.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(py_file))

    docstring_nodes = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            if (
                node.body
                and isinstance(node.body[0], ast.Expr)
                and isinstance(node.body[0].value, ast.Constant)
                and isinstance(node.body[0].value.value, str)
            ):
                docstring_nodes.add(node.body[0].value)

    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and node not in docstring_nodes:
            yield node.lineno, node.value


def test_no_instance_hardcoding_in_src_and_models():
    """检查 1：严禁在 src/ 代码逻辑和 models/ 业务规则中硬编码具体编号或地名"""
    forbidden = _extract_forbidden_instances()
    assert forbidden, "未能提取到基准实例，请检查 TESTDATA_DIR 路径"

    escaped = [
        rf"\b{re.escape(item)}\b" if item.isascii() else re.escape(item)
        for item in sorted(forbidden, key=len, reverse=True)
    ]
    pattern = re.compile("|".join(escaped))

    violations = []
    # 1. 扫描 src/ 下的非 docstring 字符串常量
    for py_file in SRC_DIR.rglob("*.py"):
        for lineno, text in _iter_non_docstring_strings(py_file):
            matches = pattern.findall(text)
            if matches:
                rel = py_file.relative_to(ROOT)
                violations.append(f"{rel}:{lineno} 命中禁止实例 {set(matches)} -> {text!r}")

    # 2. 扫描 models/ 下的 YAML（排除注释与 example_ 示例字段）
    if MODELS_DIR.exists():
        for yaml_file in MODELS_DIR.rglob("*"):
            if yaml_file.suffix not in {".yaml", ".yml"} or not yaml_file.is_file():
                continue
            for lineno, line in enumerate(yaml_file.read_text(encoding="utf-8").splitlines(), start=1):
                stripped = line.strip()
                if stripped.startswith("#") or stripped.startswith("example_"):
                    continue
                matches = pattern.findall(line)
                if matches:
                    rel = yaml_file.relative_to(ROOT)
                    violations.append(f"{rel}:{lineno} 命中禁止实例 {set(matches)} -> {stripped}")

    assert not violations, "发现数据实例硬编码（违反零实例原则）：\n" + "\n".join(violations)


def test_no_question_phrase_hardcoding_in_src():
    """检查 2：扫描 src/ 里的非 docstring 中文字符串字面量，防止将长业务问句碎片写死进代码"""
    long_chinese = re.compile(r"[\u4e00-\u9fff]{5,}")
    suspicious = []

    for py_file in SRC_DIR.rglob("*.py"):
        for lineno, raw_text in _iter_non_docstring_strings(py_file):
            text = raw_text.strip()
            if not long_chinese.search(text) or "\n" in text or len(text) > 25:
                continue
            if any(ok in text for ok in ALLOWED_CHINESE_SUBSTRINGS):
                continue
            rel = py_file.relative_to(ROOT)
            suspicious.append(f"{rel}:{lineno} 可疑业务短语硬编码: {text!r}")

    assert not suspicious, (
        "发现可疑的业务问句短语硬编码（应由 LLM 理解或移入 YAML 名词目录）：\n"
        + "\n".join(suspicious)
    )


def test_no_metric_filter_deletion_in_git_diff():
    """检查 3：防删口径作弊——检查 models/**/metric/*.yaml 是否删除了业务过滤条件"""
    if not MODELS_DIR.exists():
        return

    try:
        result = subprocess.run(
            ["git", "diff", "HEAD", "--", "models/**/metric/*.yaml", "models/**/metric/*.yml"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            # git diff 输出是 UTF-8；Windows 默认 cp1252 会读崩中文 pack 内容。
            encoding="utf-8",
            errors="replace",
            check=False,
        )
    except FileNotFoundError:
        return

    def predicate(content: str) -> str:
        text = content.strip()
        while text.startswith("-"):
            text = text[1:].strip()
        return text

    removed: list[tuple[str, str]] = []
    added: set[tuple[str, str]] = set()
    current_file = ""
    for line in result.stdout.splitlines():
        if line.startswith("--- a/"):
            current_file = line[6:]
        elif line.startswith("+") and not line.startswith("+++"):
            added.add((current_file, predicate(line[1:])))
        elif line.startswith("-") and not line.startswith("---"):
            removed.append((current_file, predicate(line[1:])))
    deleted_filters = []
    for current_file, content in removed:
        if (current_file, content) in added:
            continue
        if re.search(r"\b(filter|where|status|is_deleted|valid_from|valid_to)\b", content):
            deleted_filters.append(f"{current_file}: 删除了过滤口径 -> {content}")

    assert not deleted_filters, (
        "检测到指标 YAML 中的业务过滤口径被删除（禁止为跑通测试删减过滤条件）：\n"
        + "\n".join(deleted_filters)
    )