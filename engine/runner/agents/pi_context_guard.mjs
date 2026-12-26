/**
 * Pi 审核代码时，只能用这个文件给它的四个工具看代码：列文件、读文件、搜索、对照改动前后；它想用别的工具，都会在这里被拦下。
 *
 * Pi 自带的工具能改文件、执行命令，审核时不能用，所以由 pi_entry.py 关掉，换成这四个。
 * 能看哪些文件、读到的是不是原文，都由 review_context.py 检查，这里只负责转交。
 */
import { execFile } from "node:child_process";
import { realpathSync } from "node:fs";
import { isAbsolute } from "node:path";
import { fileURLToPath } from "node:url";
import { promisify } from "node:util";

const READ_FILE = "clarity_read_file";
const LIST_FILES = "clarity_list_files";
const SEARCH = "clarity_search";
const COMPARE_FILE = "clarity_compare_file";
const executeFile = promisify(execFile);
const TRUSTED_RUNNER = fileURLToPath(new URL("../", import.meta.url));
const READ_CODE = `import json, sys
sys.path.insert(0, sys.argv[1])
from model_common import TOOLS
from review_context import ContextStore
try:
    store = ContextStore(sys.argv[2], sys.argv[3] or None)
    params = json.load(sys.stdin)
    if sys.argv[4] not in TOOLS:
        raise ValueError("Unknown frozen context operation")
    result = getattr(store, sys.argv[4])(**params)
except (ValueError, TypeError, OSError, UnicodeError) as error:
    result = {"error": str(error)}
print(json.dumps(result, ensure_ascii=False, allow_nan=False))
`;

/**
 * contextGuard() 在 Pi 启动时装上这四个只读工具，并从此拦下其他工具。
 * 四个工具都交给同一个 ContextStore 去查，只能看到清单上的文件，不能借目录跳转或外部链接读到别处；很长的一行可以分几次读完；不会改原文，也不会运行项目里的任何程序。
 * 先要知道代码在哪（CLARITY_CONTEXT_ROOT）、用哪个 Python 去查（CLARITY_CONTEXT_PYTHON，必须是绝对路径），缺一个就报错。
 * 它只管得住 Pi 自己调用的工具；别的扩展、电脑上的恶意程序，或者别的程序同时在改文件，都不归它管。
 */
export default function contextGuard(pi) {
    const configured = process.env.CLARITY_CONTEXT_ROOT;
    if (!configured) throw new Error("Clarity frozen context root is required");
    const root = realpathSync(configured);
    const python = process.env.CLARITY_CONTEXT_PYTHON;
    if (!python || !isAbsolute(python)) throw new Error("Clarity managed Python is required");
    const audit = process.env.CLARITY_CONTEXT_LOG ?? "";

    /**
     * queryContext() 把 Pi 的一次查询交给 review_context.py，拿回结果；每查一次，就单独运行一遍上面那段固定的 Python（READ_CODE），它只会列文件、读文件、搜索、对照改动前后。
     * 这个 Python 和用户的环境隔开（-I -S）：不看用户设的 Python 环境变量，不加载另外安装的包，也不从当前目录找模块。
     * Pi 给的内容只当数据，从标准输入送进去，不写在命令里：命令出错时，报错会带上整条命令，写在里面就会跟着露出去。
     */
    async function queryContext(operation, params, signal) {
        const task = executeFile(python,
            ["-I", "-S", "-B", "-c", READ_CODE, TRUSTED_RUNNER, root, audit, operation],
            { signal, timeout: 0, maxBuffer: 4 * 1024 * 1024, encoding: "utf8", shell: false });
        // Python 提前退出或被取消时，写到一半的输入也会跟着报错；原因由下面的 await task 报，这里不用再报一次。
        task.child.stdin.on("error", () => {});
        task.child.stdin.end(JSON.stringify(params));
        const { stdout } = await task;
        const result = JSON.parse(stdout);
        if (result !== null && typeof result === "object" && Object.hasOwn(result, "error")) {
            throw new Error(result.error);
        }
        return result;
    }

    pi.registerTool({
        name: READ_FILE,
        label: "Read frozen original text",
        description: "Read bounded original frozen text. " +
            "Use the exact original repository-relative path from context.json and explicit current/baseline version; " +
            "never use an absolute path or current/ or baseline/ view prefix. Lines and Unicode-character columns are " +
            "one-based. Text retains original newlines. numbered_text labels original lines for citation; its number " +
            "prefixes are not source text. Continue with next.start_line and next.start_column until next " +
            "is null when complete text is needed. Cite original path/line/text, not pagination metadata.",
        parameters: {
            type: "object", required: ["path"], additionalProperties: false,
            properties: {
                path: { type: "string", minLength: 1, maxLength: 4096 },
                version: { type: "string", enum: ["current", "baseline"] },
                start_line: { type: "integer", minimum: 1 },
                line_count: { type: "integer", minimum: 1, maximum: 200 },
                start_column: { type: "integer", minimum: 1 },
                char_limit: { type: "integer", minimum: 1, maximum: 16000 },
            },
        },
        /** execute() 读出 Pi 要的那一段原文；路径、行号对不对，由 ContextStore 检查。 */
        async execute(_id, params, signal) {
            const result = await queryContext("read_file", params, signal);
            return { content: [{ type: "text", text: JSON.stringify(result) }], details: result };
        },
    });

    /** registerDiscovery() 装上列文件、搜索、对照改动前后这三个工具，让 Pi 自己决定去查什么。不用 Pi 自带的搜索，因为它会一层层往下找，可能找到清单以外的文件；这三个工具和读文件用的是同一份清单，不会找到外面去。 */
    function registerDiscovery(name, operation, label, description, properties, required = []) {
        pi.registerTool({
            name, label, description,
            parameters: { type: "object", properties, required, additionalProperties: false },
            async execute(_id, params, signal) {
                const result = await queryContext(operation, params, signal);
                return { content: [{ type: "text", text: JSON.stringify(result) }], details: result };
            },
        });
    }
    const discoveryProperties = {
        version: { type: "string", enum: ["current", "baseline"] },
        prefix: { type: "string", maxLength: 4096 },
        offset: { type: "integer", minimum: 0 },
        limit: { type: "integer", minimum: 1, maximum: 100 },
    };
    registerDiscovery(LIST_FILES, "list_files", "List frozen source",
        "List metadata for source available in this frozen Git version without reading file bodies. " +
        "Use original repository-relative prefixes, current/baseline versions, and next_offset. " +
        "A null line count means the source has not been decoded; line_ranges limits strict fragment access.",
        discoveryProperties);
    registerDiscovery(SEARCH, "search", "Search frozen source",
        "Search a literal case-sensitive string in allowed frozen source. Search chooses context, " +
        "not review targets. Results give original paths and line numbers; unreadable content is reported separately.",
        { ...discoveryProperties, query: { type: "string", minLength: 1, maxLength: 1000 } }, ["query"]);
    registerDiscovery(COMPARE_FILE, "compare_file", "Compare old and new",
        "Show how one file changed: the baseline and current versions in one view. Each row has the old line number, " +
        "the new line number, a sign and the original line: '-' was removed, '+' was added, no sign is unchanged. " +
        "Long unchanged parts are folded into '... N unchanged lines'. Reading only the current version cannot show " +
        "what a change removed. Numbers and signs are not source text; quote only the line after them. Continue with " +
        "next.start_row and next.start_column until next is null. For a moved file pass its former path as old_path. " +
        "A null comparison states its reason, for example unchanged or no_old_version.",
        {
            path: { type: "string", minLength: 1, maxLength: 4096 },
            old_path: { type: "string", maxLength: 4096 },
            start_row: { type: "integer", minimum: 1 },
            start_column: { type: "integer", minimum: 1 },
            char_limit: { type: "integer", minimum: 1, maximum: 16000 },
        }, ["path"]);

    /** guardCall() 在 Pi 每次用工具之前检查，只放行 Clarity 的 4 个只读工具，其他工具一律拦下；能读哪些文件由 ContextStore 按清单检查。 */
    pi.on("tool_call", async function guardCall(event) {
        if (![READ_FILE, LIST_FILES, SEARCH, COMPARE_FILE].includes(event.toolName)) {
            return { block: true, reason: "Use the frozen source list, search, read, and compare tools" };
        }
    });
}
