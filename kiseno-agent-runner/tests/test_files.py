import httpx
import pytest

from app.files import MAX_FILE_BYTES, MAX_FILES, FileRejected, OutputFile, add_file, clean_name, describe, make_file
from app.litellm_client import Caller, LiteLLMGateway
from app.loop import LoopConfig, run_agent
from app.spec import build_catalog
from fakes import FakeLiteLLM, text_reply, tool_reply


def agent(create_files: bool):
    yaml = f"apiVersion: kiseno/v1\nname: helper\ndescription: Helps.\ncreate_files: {str(create_files).lower()}\n"
    catalog = build_catalog([("helper", {"agent.yaml": yaml})], [])
    assert not catalog.invalid, catalog.invalid
    return catalog.agents["helper"]


async def run(fake: FakeLiteLLM, definition, files: list[OutputFile] | None):
    statuses: list[str] = []

    async def on_status(text: str) -> None:
        statuses.append(text)

    client = httpx.AsyncClient(base_url="http://litellm.test", transport=fake.transport())
    answer = await run_agent(
        definition,
        agent_key="sk-agent",
        caller=Caller(user_id="u-1"),
        user_text="Mach mir eine Liste",
        gateway=LiteLLMGateway(client, llm_timeout=10),
        config=LoopConfig(model="qwen3-8-27b", max_turns=5, tool_result_max_chars=500),
        on_status=on_status,
        output_files=files,
    )
    return answer, statuses


def offered(fake: FakeLiteLLM) -> set[str]:
    body = fake.calls_to("POST", "/v1/chat/completions")[0].body
    return {t["function"]["name"] for t in body.get("tools") or []}


@pytest.mark.asyncio
async def test_create_file_collects_the_file_and_tells_the_model():
    fake = FakeLiteLLM()
    fake.chat_script = [
        tool_reply(("create_file", {"name": "../liste.csv", "content": "Name,Ort\nRAG,Potsdam\n"})),
        text_reply("Hier ist die Liste."),
    ]
    files: list[OutputFile] = []

    answer, statuses = await run(fake, agent(create_files=True), files)

    assert answer == "Hier ist die Liste."
    assert "create_file" in offered(fake)
    assert files == [OutputFile("liste.csv", "text/csv", "\ufeffName,Ort\nRAG,Potsdam\n".encode())]
    assert statuses == ["Creating liste.csv"]
    tool_turn = fake.calls_to("POST", "/v1/chat/completions")[1].body["messages"][-1]
    assert tool_turn["role"] == "tool"
    assert tool_turn["content"].startswith("Created liste.csv (2 lines, 1 KB). It is attached to your answer")


@pytest.mark.asyncio
async def test_a_rejected_file_is_an_error_the_model_can_fix():
    fake = FakeLiteLLM()
    fake.chat_script = [
        tool_reply(("create_file", {"name": "liste.xlsx", "content": "a"})),
        tool_reply(("create_file", {"name": "liste.csv", "content": "a,b\n"})),
        text_reply("Fertig."),
    ]
    files: list[OutputFile] = []

    await run(fake, agent(create_files=True), files)

    first_result = fake.calls_to("POST", "/v1/chat/completions")[1].body["messages"][-1]["content"]
    assert first_result.startswith("Error: the name must end in .csv, .md, .txt")
    assert [f.name for f in files] == ["liste.csv"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("create_files", "files"), [(False, []), (True, None)], ids=["switched-off", "no-collector"])
async def test_create_file_is_offered_only_when_switched_on_and_collected(create_files, files):
    fake = FakeLiteLLM()
    fake.chat_script = [tool_reply(("create_file", {"name": "a.csv", "content": "a"})), text_reply("Ohne Datei.")]

    await run(fake, agent(create_files=create_files), files)

    assert "create_file" not in offered(fake)
    result = fake.calls_to("POST", "/v1/chat/completions")[1].body["messages"][-1]["content"]
    assert result == "Error: tool 'create_file' is not available"
    assert not files


def test_names_are_cleaned():
    assert clean_name("../../etc/passwd.csv") == "passwd.csv"
    assert clean_name("C:\\Users\\x\\Bericht März.md") == "Bericht März.md"
    assert clean_name("a/b<c>|d.txt") == "b_c__d.txt"
    assert clean_name("  .hidden.csv. ") == "hidden.csv"


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        ({"name": "x.exe", "content": "a"}, "must end in"),
        ({"name": ".csv", "content": "a"}, "must end in"),
        ({"name": "x.csv", "content": "  \n"}, "empty"),
        ({"name": "x.csv"}, "must both be text"),
        ({"name": "x.md", "content": "x" * (MAX_FILE_BYTES + 1)}, "larger than"),
    ],
)
def test_bad_files_are_rejected(arguments, message):
    with pytest.raises(FileRejected, match=message):
        make_file(arguments, [])


def test_file_limit_and_replacing_by_name():
    files: list[OutputFile] = []
    for i in range(MAX_FILES):
        add_file(files, make_file({"name": f"f{i}.txt", "content": "x"}, files))
    with pytest.raises(FileRejected, match="at most"):
        make_file({"name": "extra.txt", "content": "x"}, files)
    add_file(files, make_file({"name": "f0.txt", "content": "neu"}, files))
    assert len(files) == MAX_FILES
    assert files[-1] == OutputFile("f0.txt", "text/plain", b"neu")


def test_markdown_has_no_byte_order_mark_and_is_described():
    file = make_file({"name": "protokoll.md", "content": "# Protokoll\n\n- Punkt\n"}, [])
    assert file == OutputFile("protokoll.md", "text/markdown", b"# Protokoll\n\n- Punkt\n")
    assert describe(file).startswith("Created protokoll.md (3 lines, 1 KB).")
