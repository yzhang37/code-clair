# 给维护本仓库的 AI

这里只写修改 Clarity 时容易弄错的事。本文件不随安装带到用户的项目；怎么使用 Clarity，见 README.md。

## metacases 不是案例

- `current/` 是正式标准：`rules.md` 是写代码和审代码的依据，`cases/` 用来检验 `rules.md`。平时说的“规则”“案例”只指这里。
- `tests/metacases/` 是内部材料，只用来检验 `engine/principles.md`：坏的规则和案例能不能拦住，好的会不会误伤。里面的文件看起来像规则和案例，但不能拿来写代码或审代码。

修改时：

- metacases 里有些内容是故意写错的，例如写进具体产品名、把同一个问题拆成三份。不要改好、合并或删掉，否则试不出 `principles.md` 的漏洞。哪些该打回、哪些该通过，见 `tests/metacases/answers.json`。
- 不要在材料里写明它是 metacase，也不要写它该不该通过：参加检验的 AI 会读到，等于先看了答案。
- 两边互不影响：改了一边，不用跟着改另一边；不要互相抄内容，也不要给 metacases 编号。
- 只有修改 `engine/principles.md` 时才用到 metacases；怎么加、怎么运行，见 `tests/metacases/check_principles.py` 开头。
- metacases 不写进 README，也不随安装带到用户的项目。
