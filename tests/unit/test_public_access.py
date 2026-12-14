"""B-05: run-time code reads public task records and the frozen ID lists through `public`."""

import traceback

import pytest

from devteam.benchmark import public
from devteam.domain.models import FunctionSignature, PublicTask


@pytest.fixture
def public_folder(tmp_path, monkeypatch):
    monkeypatch.setenv("DEVTEAM_PUBLIC_DATA_DIR", str(tmp_path))
    return tmp_path


def test_a_public_record_is_read_and_validated(public_folder) -> None:
    signature = FunctionSignature(name="add", parameters=["a", "b=0"])
    task = PublicTask(task_id=7, text="Add two numbers.", signature=signature)
    (public_folder / "7.json").write_text(task.model_dump_json())

    assert public.load_public_task(7) == task


def test_a_missing_record_says_which_commands_to_run(public_folder) -> None:
    with pytest.raises(FileNotFoundError, match="devteam data split"):
        public.load_public_task(8)


def test_a_record_with_another_task_id_is_refused(public_folder) -> None:
    (public_folder / "9.json").write_text('{"task_id": 10, "text": "Add.", "signature": null}')

    with pytest.raises(ValueError, match="holds task 10, not task 9"):
        public.load_public_task(9)


def test_a_record_with_a_hidden_field_is_refused(public_folder) -> None:
    (public_folder / "5.json").write_text(
        '{"task_id": 5, "text": "Add.", "signature": null, "tests": ["assert add(1, 1) == 2"]}'
    )

    with pytest.raises(ValueError, match="tests"):
        public.load_public_task(5)


def test_an_invalid_public_record_is_refused_without_its_content(public_folder) -> None:
    # What a hidden record looks like to the loader if the public folder setting is wrong.
    (public_folder / "2.json").write_text(
        '{"task_id": 2, "entry_point": "add", "asserts": ["assert made_up_hidden(1) == 2"]}'
    )

    with pytest.raises(ValueError, match="not a valid public record") as caught:
        public.load_public_task(2)

    assert "asserts" in str(caught.value)  # the field is named
    assert "made_up_hidden" not in str(caught.value)  # its content is not
    # Nor is it in the traceback: pydantic's own error, which quotes the input, is not shown.
    assert "made_up_hidden" not in "".join(traceback.format_exception(caught.value))


def test_a_public_record_that_is_not_utf8_is_refused_without_its_content(public_folder) -> None:
    (public_folder / "2.json").write_bytes(b'{"task_id": 2, "text": "made-up hidden \xff"}')

    with pytest.raises(ValueError, match="not UTF-8 text") as caught:
        public.load_public_task(2)

    assert "made-up hidden" not in str(caught.value)
    assert "made-up hidden" not in repr(caught.value)
    # The decode error, whose repr holds the whole file, is not shown with it.
    assert caught.value.__suppress_context__


class IntThatFormatsAsAPath(int):
    def __format__(self, spec: str) -> str:
        return "../hidden/2"


@pytest.mark.parametrize(
    "task_id",
    ["../hidden/2", "2", True, 0, -3, 2.0, IntThatFormatsAsAPath(2)],
    ids=["path", "digit string", "bool", "zero", "negative", "float", "int subclass"],
)
def test_a_task_id_that_is_not_a_whole_number_from_1_is_refused(
    tmp_path, monkeypatch, task_id
) -> None:
    monkeypatch.setenv("DEVTEAM_PUBLIC_DATA_DIR", str(tmp_path / "public"))
    (tmp_path / "public").mkdir()
    (tmp_path / "public" / "2.json").write_text('{"task_id": 2, "text": "Add.", "signature": null}')
    (tmp_path / "hidden").mkdir()
    (tmp_path / "hidden" / "2.json").write_text('{"task_id": 2, "asserts": ["made-up hidden"]}')

    with pytest.raises(ValueError, match="whole number from 1 up") as caught:
        public.load_public_task(task_id)

    assert "made-up hidden" not in str(caught.value)


def test_task_ids_are_read_one_per_line(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(public, "SPLITS_DIR", tmp_path)
    (tmp_path / "dev.txt").write_text("511\n17\n\n602\n")

    assert public.load_task_ids("dev") == [511, 17, 602]


def test_a_list_that_is_not_frozen_yet_says_so(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(public, "SPLITS_DIR", tmp_path)

    with pytest.raises(FileNotFoundError, match="B-09"):
        public.load_task_ids("heldout_100")
