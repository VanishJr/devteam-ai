"""B-05: run-time code reads public task records and the frozen ID lists through `public`."""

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


@pytest.mark.parametrize("task_id", ["../hidden/2", "2", True, 0, -3, 2.0])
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
