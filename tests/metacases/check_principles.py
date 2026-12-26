#!/usr/bin/env python3
"""check_principles.py 用 metacases 检验 principles.md：该打回的要打回，该通过的不能误伤。

principles.md 负责检查 rules 和案例，它自己有没有漏洞，要靠这里的 metacases 发现。
metacase 是答案已知的材料，专门用来试 principles.md，不是 current/cases 里的正式案例；内容另外编写，不从正式案例抄，也不编号，两边互不影响。
metacases 只在原厂仓库内部使用：不随安装带到用户的项目，也不写进给用户看的说明。
判断由项目现有的 check-fixtures-quality 和 check-rules-quality 完成，这里只准备材料、对答案。
每份材料都在临时目录里检查，答案留在本脚本一侧，模型看不到；检查会真实调用模型，因此不属于 make test。

修改 principles.md 时，先加一个现在答不对的 metacase，再改正文；`--engine` 指向旧版引擎，可以确认旧版确实答不对。
新加时建一个文件夹放材料，并在 answers.json 写上它试哪一条、材料是 rules 还是 cases、该打回还是该通过。
"""

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parent
ENGINE = ROOT.parents[1] / "engine"
sys.path.insert(0, str(ENGINE / "runner"))
from agent_choice import AgentNotChosen, ask_agent, chosen_agent
from agents import AGENTS
CHECKS_AT_ONCE = 8  # 每次检查主要在等模型回复；同时开太多会触发调用限制，也会拖慢本机。


def read_answers():
    """read_answers() 读取每个 metacase 的固定答案，以及被试的每一条在 principles.md 里的原文。"""
    return json.loads((ROOT / "answers.json").read_text(encoding="utf-8"))


def grade(answer, anchors, principles, result):
    """grade() 对照固定答案，返回 match、mismatch 或 unfinished，以及命中被测条款的意见和其他意见。

    坏材料必须因为被测条款被打回；因别的毛病被打回，说明这一条仍没有起作用。
    好材料允许有其他意见，只是不能被任何一条被测条款误伤。
    检查没有跑完时不算答对，也不算答错。
    """
    findings = [(material["path"], finding) for material in (result or {}).get("materials", [])
                for finding in material["findings"]]
    lines = principles.splitlines()

    def cites(finding, names):
        text = lines[finding["principle_line"] - 1]
        return any(anchor in text for name in names for anchor in anchors[name])

    rejecting = answer["expect"] == "reject"
    tested = [answer["principle"]] if rejecting else list(anchors)
    caught = [item for item in findings if cites(item[1], tested)]
    others = [item for item in findings if item not in caught]
    if result is None or result["status"] == "incomplete":
        return "unfinished", caught, others
    return "match" if bool(caught) == rejecting else "mismatch", caught, others


def check(name, material, engine, agent):
    """check() 把一个 metacase 放进临时目录，用指定引擎检查一次；没有产生结果时返回 None 和程序输出。

    现有检查只读 rules.md 和 cases/，所以在临时目录里按 material 摆成那个样子，用完就删。
    """
    kind = {"rules": "rules", "cases": "fixtures"}[material]
    with tempfile.TemporaryDirectory(prefix="clarity-metacase-") as directory:
        repo = Path(directory).resolve()
        current = repo / ".clarity/current"
        if material == "rules":
            current.mkdir(parents=True)
            [document] = (ROOT / name).glob("*.md")
            shutil.copyfile(document, current / "rules.md")
        else:
            shutil.copytree(ROOT / name, current / "cases")
        shutil.copytree(engine, repo / ".clarity/engine", ignore=shutil.ignore_patterns("__pycache__", ".DS_Store", "test_*.py"))
        config = repo / "config.json"
        config.write_text(json.dumps({"agent": agent}), encoding="utf-8")
        run = subprocess.run([sys.executable, str(repo / ".clarity/engine/runner/review.py"), f"check-{kind}-quality",
                              "--repo", str(repo), "--config", str(config)],
                             cwd=repo, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                             # 环境变量优先于上面的设置，两处要一致；旧版引擎只认设置。
                             env={**os.environ, "CLAIR_AGENT": agent})
        saved = list(repo.glob(f".clarity/.local/material-checks/{kind}/run-*/result.json"))
        return (json.loads(saved[0].read_text(encoding="utf-8")) if saved else None), run.stdout + run.stderr


def main():
    """main() 逐个对答案；退出码 0 表示全部答对，1 表示有答错，2 表示有检查没跑完。"""
    answers = read_answers()
    metacases = answers["metacases"]
    parser = argparse.ArgumentParser(description="用 metacases 检验 principles.md")
    parser.add_argument("names", nargs="*", metavar="METACASE", help="只跑指定的 metacase；不写就全部跑")
    parser.add_argument("--engine", type=Path, default=ENGINE, help="被检验的引擎目录，默认是本仓库的 engine/")
    parser.add_argument("--repeat", type=int, default=2, help="每个跑几次；模型每次回答可能不同，默认 2 次")
    parser.add_argument("--agent", metavar="NAME", help="用哪家 AI：" + "、".join(AGENTS) + "；不写就看 CLAIR_AGENT，再没有就问")
    options = parser.parse_args()
    unknown = sorted(set(options.names) - set(metacases))
    if unknown or options.repeat < 1:
        parser.error("没有这些 metacase：" + "、".join(unknown) if unknown else "--repeat 至少是 1")
    try:
        agent = chosen_agent(options.agent, {}) or ask_agent()
    except AgentNotChosen as error:
        sys.exit(str(error))
    principles = (options.engine / "principles.md").read_text(encoding="utf-8")
    names = options.names or list(metacases)
    for principle in sorted({metacases[name]["principle"] for name in names}):
        if not any(anchor in principles for anchor in answers["principles"][principle]):
            print(f"注意：这份 principles.md 里找不到 {principle} 对应的原文。旧版本来就没有时属正常；若是改了措辞，请同步 answers.json。")
    jobs = [(name, number) for name in names for number in range(1, options.repeat + 1)]
    with ThreadPoolExecutor(CHECKS_AT_ONCE) as pool:
        results = list(pool.map(lambda job: check(job[0], metacases[job[0]]["material"], options.engine.resolve(), agent), jobs))
    counts = {"match": 0, "mismatch": 0, "unfinished": 0}
    words = {"match": "答对", "mismatch": "答错", "unfinished": "没跑完", "reject": "该打回", "accept": "该通过"}
    for (name, number), (result, log) in zip(jobs, results):
        answer = metacases[name]
        verdict, caught, others = grade(answer, answers["principles"], principles, result)
        counts[verdict] += 1
        print(f"[{words[verdict]}] {name} 第 {number} 次：{words[answer['expect']]}，被测条款提出 {len(caught)} 条意见，其他意见 {len(others)} 条")
        if verdict == "unfinished":
            print("    " + (result["summary"] if result else log.strip()[-600:]))
        for path, finding in caught:
            print(f"    {Path(path).name} 第 {finding['material_line']} 行：{finding['reason']}")
        for path, finding in others if verdict == "mismatch" else []:
            print(f"    （其他意见）{Path(path).name} 第 {finding['material_line']} 行：{finding['reason']}")
    print(f"答对 {counts['match']}，答错 {counts['mismatch']}，没跑完 {counts['unfinished']}")
    return 2 if counts["unfinished"] else 1 if counts["mismatch"] else 0


if __name__ == "__main__":
    sys.exit(main())
