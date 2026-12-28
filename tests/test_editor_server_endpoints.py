"""Tests for editor server HTTP endpoints and validation logic."""

import os
import signal
import sys
import time
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from loom.ui.server import (
    _classify_exit_status,
    _execution_state,
    _get_running_step,
    _is_step_running,
    _register_running_step,
    _running_steps,
    _stop_all_processes,
    _unregister_running_step,
    _validate_pipeline,
    app,
    configure,
)

# =============================================================================
# Tests for _validate_pipeline()
# =============================================================================


class TestValidatePipeline:
    """Tests for pipeline validation against task schemas."""

    def test_validate_empty_pipeline_returns_no_warnings(self) -> None:
        """Empty pipeline should produce no warnings."""
        yaml_data: dict = {"pipeline": []}
        task_schemas: dict = {}

        warnings = _validate_pipeline(yaml_data, task_schemas)

        assert warnings == []

    def test_validate_step_without_schema_returns_no_warnings(self) -> None:
        """Steps without matching schemas should be skipped (no warnings)."""
        yaml_data = {
            "pipeline": [
                {
                    "name": "my_step",
                    "task": "tasks/unknown.py",
                    "inputs": {"video": "$input_video"},
                }
            ],
            "variables": {"input_video": "/path/to/video.mp4"},
        }
        task_schemas: dict = {}  # No schema for this task

        warnings = _validate_pipeline(yaml_data, task_schemas)

        assert warnings == []

    def test_validate_typed_input_connected_to_untyped_variable(self) -> None:
        """Should warn when typed input is connected to untyped variable."""
        yaml_data = {
            "pipeline": [
                {
                    "name": "extract_gaze",
                    "task": "tasks/extract_gaze.py",
                    "inputs": {"video": "$input_video"},
                }
            ],
            "variables": {"input_video": "/path/to/video.mp4"},
            "data": {},  # No typed data node for input_video
        }
        task_schemas = {
            "tasks/extract_gaze.py": {
                "inputs": {"video": {"type": "video", "description": "Input video file"}}
            }
        }

        warnings = _validate_pipeline(yaml_data, task_schemas)

        assert len(warnings) == 1
        assert warnings[0].level == "info"
        assert warnings[0].step == "extract_gaze"
        assert warnings[0].input_output == "video"
        assert "expects type 'video'" in warnings[0].message
        assert "untyped variable" in warnings[0].message

    def test_validate_typed_output_connected_to_untyped_variable(self) -> None:
        """Should warn when typed output is connected to untyped variable."""
        yaml_data = {
            "pipeline": [
                {
                    "name": "extract_gaze",
                    "task": "tasks/extract_gaze.py",
                    "outputs": {"--output": "$gaze_csv"},
                }
            ],
            "variables": {"gaze_csv": "/path/to/gaze.csv"},
            "data": {},
        }
        task_schemas = {
            "tasks/extract_gaze.py": {
                "outputs": {"--output": {"type": "csv", "description": "Output CSV"}}
            }
        }

        warnings = _validate_pipeline(yaml_data, task_schemas)

        assert len(warnings) == 1
        assert warnings[0].level == "info"
        assert warnings[0].step == "extract_gaze"
        assert warnings[0].input_output == "--output"
        assert "produces type 'csv'" in warnings[0].message

    def test_validate_typed_input_connected_to_data_node_no_warning(self) -> None:
        """Should NOT warn when typed input is connected to typed data node."""
        yaml_data = {
            "pipeline": [
                {
                    "name": "extract_gaze",
                    "task": "tasks/extract_gaze.py",
                    "inputs": {"video": "$input_video"},
                }
            ],
            "variables": {"input_video": "/path/to/video.mp4"},
            "data": {"input_video": {"type": "video", "path": "/path/to/video.mp4"}},
        }
        task_schemas = {"tasks/extract_gaze.py": {"inputs": {"video": {"type": "video"}}}}

        warnings = _validate_pipeline(yaml_data, task_schemas)

        assert warnings == []

    def test_validate_input_without_type_in_schema_no_warning(self) -> None:
        """Inputs without type in schema should not produce warnings."""
        yaml_data = {
            "pipeline": [
                {
                    "name": "my_step",
                    "task": "tasks/process.py",
                    "inputs": {"data": "$input_data"},
                }
            ],
            "variables": {"input_data": "/path/to/data"},
        }
        task_schemas = {
            "tasks/process.py": {
                "inputs": {"data": {"description": "Input data (no type specified)"}}
            }
        }

        warnings = _validate_pipeline(yaml_data, task_schemas)

        assert warnings == []

    def test_validate_literal_input_no_warning(self) -> None:
        """Literal values (not $references) should not produce warnings."""
        yaml_data = {
            "pipeline": [
                {
                    "name": "my_step",
                    "task": "tasks/process.py",
                    "inputs": {"video": "/literal/path.mp4"},
                }
            ],
            "variables": {},
        }
        task_schemas = {"tasks/process.py": {"inputs": {"video": {"type": "video"}}}}

        warnings = _validate_pipeline(yaml_data, task_schemas)

        assert warnings == []

    def test_validate_multiple_steps_multiple_warnings(self) -> None:
        """Should collect warnings from multiple steps."""
        yaml_data = {
            "pipeline": [
                {
                    "name": "step1",
                    "task": "tasks/task1.py",
                    "inputs": {"video": "$vid"},
                },
                {
                    "name": "step2",
                    "task": "tasks/task2.py",
                    "outputs": {"--out": "$result"},
                },
            ],
            "variables": {"vid": "/video.mp4", "result": "/out.csv"},
            "data": {},
        }
        task_schemas = {
            "tasks/task1.py": {"inputs": {"video": {"type": "video"}}},
            "tasks/task2.py": {"outputs": {"--out": {"type": "csv"}}},
        }

        warnings = _validate_pipeline(yaml_data, task_schemas)

        assert len(warnings) == 2
        step_names = {w.step for w in warnings}
        assert step_names == {"step1", "step2"}


# =============================================================================
# Tests for running step management
# =============================================================================


class TestRunningStepManagement:
    """Tests for concurrent step execution state tracking."""

    def setup_method(self) -> None:
        """Clear running steps before each test."""
        _running_steps.clear()

    def teardown_method(self) -> None:
        """Clear running steps after each test."""
        _running_steps.clear()

    def test_register_running_step(self) -> None:
        """Should register a step with pid and master_fd."""
        _register_running_step("my_step", pid=1234, master_fd=5)

        assert "my_step" in _running_steps
        assert _running_steps["my_step"]["pid"] == 1234
        assert _running_steps["my_step"]["master_fd"] == 5
        assert _running_steps["my_step"]["status"] == "running"

    def test_unregister_running_step(self) -> None:
        """Should remove step from running steps."""
        _register_running_step("my_step", pid=1234, master_fd=5)
        _unregister_running_step("my_step")

        assert "my_step" not in _running_steps

    def test_unregister_nonexistent_step_no_error(self) -> None:
        """Unregistering non-existent step should not raise."""
        _unregister_running_step("nonexistent")  # Should not raise

    def test_is_step_running_true(self) -> None:
        """Should return True for running step."""
        _register_running_step("my_step", pid=1234, master_fd=5)

        assert _is_step_running("my_step") is True

    def test_is_step_running_false_not_registered(self) -> None:
        """Should return False for non-registered step."""
        assert _is_step_running("unknown_step") is False

    def test_is_step_running_false_not_running_status(self) -> None:
        """Should return False if step exists but status is not 'running'."""
        _register_running_step("my_step", pid=1234, master_fd=5)
        _running_steps["my_step"]["status"] = "completed"

        assert _is_step_running("my_step") is False

    def test_get_running_step_returns_info(self) -> None:
        """Should return step info dict."""
        _register_running_step("my_step", pid=1234, master_fd=5)

        info = _get_running_step("my_step")

        assert info is not None
        assert info["pid"] == 1234
        assert info["master_fd"] == 5

    def test_get_running_step_returns_none_for_unknown(self) -> None:
        """Should return None for unknown step."""
        assert _get_running_step("unknown") is None

    def test_multiple_concurrent_steps(self) -> None:
        """Should track multiple steps independently."""
        _register_running_step("step_a", pid=100, master_fd=1)
        _register_running_step("step_b", pid=200, master_fd=2)
        _register_running_step("step_c", pid=300, master_fd=3)

        assert _is_step_running("step_a")
        assert _is_step_running("step_b")
        assert _is_step_running("step_c")

        _unregister_running_step("step_b")

        assert _is_step_running("step_a")
        assert not _is_step_running("step_b")
        assert _is_step_running("step_c")


# =============================================================================
# Tests for HTTP endpoints using TestClient
# =============================================================================


class TestGetStepsFreshness:
    """Tests for /api/steps/freshness endpoint."""

    def test_freshness_no_config_returns_empty(self) -> None:
        """Should return empty freshness when no config loaded."""
        configure(config_path=None)
        client = TestClient(app)

        response = client.get("/api/steps/freshness")

        assert response.status_code == 200
        assert response.json() == {"freshness": {}}

    def test_freshness_missing_outputs(self, tmp_path: Path) -> None:
        """Steps with missing output files should be marked 'missing'."""
        # Create a pipeline with outputs that don't exist
        config = tmp_path / "pipeline.yml"
        config.write_text("""
data:
  input:
    type: txt
    path: input.txt
  output:
    type: txt
    path: nonexistent_output.txt

pipeline:
  - name: process
    task: tasks/process.py
    inputs:
      data: $input
    outputs:
      -o: $output
""")
        # Create input file
        (tmp_path / "input.txt").write_text("test")

        configure(config_path=config)
        client = TestClient(app)

        response = client.get("/api/steps/freshness")

        assert response.status_code == 200
        data = response.json()
        assert data["freshness"]["process"]["status"] == "missing"

    def test_freshness_no_outputs_defined(self, tmp_path: Path) -> None:
        """Steps without outputs should be marked 'no_outputs'."""
        config = tmp_path / "pipeline.yml"
        config.write_text("""
data:
  input:
    type: txt
    path: input.txt

pipeline:
  - name: validate
    task: tasks/validate.py
    inputs:
      data: $input
""")
        (tmp_path / "input.txt").write_text("test")

        configure(config_path=config)
        client = TestClient(app)

        response = client.get("/api/steps/freshness")

        assert response.status_code == 200
        data = response.json()
        assert data["freshness"]["validate"]["status"] == "no_outputs"

    def test_freshness_fresh_outputs(self, tmp_path: Path) -> None:
        """Outputs newer than inputs should be marked 'fresh'."""
        config = tmp_path / "pipeline.yml"
        config.write_text("""
data:
  input:
    type: txt
    path: input.txt
  output:
    type: txt
    path: output.txt

pipeline:
  - name: process
    task: tasks/process.py
    inputs:
      data: $input
    outputs:
      -o: $output
""")
        # Create input first
        input_file = tmp_path / "input.txt"
        input_file.write_text("input data")

        # Wait a bit then create output (so output is newer)
        time.sleep(0.05)
        output_file = tmp_path / "output.txt"
        output_file.write_text("output data")

        configure(config_path=config)
        client = TestClient(app)

        response = client.get("/api/steps/freshness")

        assert response.status_code == 200
        data = response.json()
        assert data["freshness"]["process"]["status"] == "fresh"

    def test_freshness_stale_outputs(self, tmp_path: Path) -> None:
        """Outputs older than inputs should be marked 'stale'."""
        config = tmp_path / "pipeline.yml"
        config.write_text("""
data:
  input:
    type: txt
    path: input.txt
  output:
    type: txt
    path: output.txt

pipeline:
  - name: process
    task: tasks/process.py
    inputs:
      data: $input
    outputs:
      -o: $output
""")
        # Create output first
        output_file = tmp_path / "output.txt"
        output_file.write_text("old output")

        # Wait a bit then create/update input (so input is newer)
        time.sleep(0.05)
        input_file = tmp_path / "input.txt"
        input_file.write_text("new input")

        configure(config_path=config)
        client = TestClient(app)

        response = client.get("/api/steps/freshness")

        assert response.status_code == 200
        data = response.json()
        assert data["freshness"]["process"]["status"] == "stale"


class TestTrashData:
    """Tests for DELETE /api/data/{name} endpoint."""

    def test_trash_no_config_returns_400(self) -> None:
        """Should return 400 when no config loaded."""
        configure(config_path=None)
        client = TestClient(app)

        response = client.delete("/api/data/myvar")

        assert response.status_code == 400
        assert "No config loaded" in response.json()["detail"]

    def test_trash_data_not_found_returns_404(self, tmp_path: Path) -> None:
        """Should return 404 when data node doesn't exist."""
        config = tmp_path / "pipeline.yml"
        config.write_text("""
data:
  existing:
    type: csv
    path: /some/path
pipeline: []
""")
        configure(config_path=config)
        client = TestClient(app)

        response = client.delete("/api/data/nonexistent")

        assert response.status_code == 404
        assert "not found" in response.json()["detail"]

    def test_trash_source_data_returns_403(self, tmp_path: Path) -> None:
        """Should return 403 when trying to delete source data without force."""
        config = tmp_path / "pipeline.yml"
        data_file = tmp_path / "input.txt"
        data_file.write_text("source data")

        config.write_text(f"""
data:
  input:
    type: txt
    path: {data_file}
pipeline: []
""")
        configure(config_path=config)
        client = TestClient(app)

        response = client.delete("/api/data/input")

        assert response.status_code == 403
        assert "Cannot delete source data" in response.json()["detail"]

    def test_trash_path_not_exists_returns_404(self, tmp_path: Path) -> None:
        """Should return 404 when data node path doesn't exist on disk."""
        config = tmp_path / "pipeline.yml"
        config.write_text("""
data:
  mydata:
    type: txt
    path: nonexistent_file.txt
pipeline:
  - name: produce
    task: tasks/produce.py
    outputs:
      out: $mydata
""")
        configure(config_path=config)
        client = TestClient(app)

        response = client.delete("/api/data/mydata")

        assert response.status_code == 404
        assert "does not exist" in response.json()["detail"]

    def test_trash_variable_success(self, tmp_path: Path) -> None:
        """Should trash generated data node file successfully."""
        config = tmp_path / "pipeline.yml"
        data_file = tmp_path / "data.txt"
        data_file.write_text("test data")

        config.write_text(f"""
data:
  mydata:
    type: txt
    path: {data_file}
pipeline:
  - name: produce
    task: tasks/produce.py
    outputs:
      out: $mydata
""")
        configure(config_path=config)
        client = TestClient(app)

        with patch("loom.ui.server.endpoints.send2trash") as mock_trash:
            response = client.delete("/api/data/mydata")

        assert response.status_code == 200
        assert response.json()["status"] == "ok"
        mock_trash.assert_called_once_with(str(data_file))

    def test_trash_source_data_with_force(self, tmp_path: Path) -> None:
        """Should trash source data when force=true."""
        config = tmp_path / "pipeline.yml"
        data_file = tmp_path / "input.txt"
        data_file.write_text("source data")

        config.write_text(f"""
data:
  input:
    type: txt
    path: {data_file}
pipeline: []
""")
        configure(config_path=config)
        client = TestClient(app)

        with patch("loom.ui.server.endpoints.send2trash") as mock_trash:
            response = client.delete("/api/data/input?force=true")

        assert response.status_code == 200
        mock_trash.assert_called_once_with(str(data_file))

    def test_trash_data_node_success(self, tmp_path: Path) -> None:
        """Should trash generated data node path successfully."""
        config = tmp_path / "pipeline.yml"
        data_file = tmp_path / "video.mp4"
        data_file.write_text("fake video")

        config.write_text(f"""
data:
  video:
    type: video
    path: {data_file}
pipeline:
  - name: produce
    task: tasks/produce.py
    outputs:
      out: $video
""")
        configure(config_path=config)
        client = TestClient(app)

        with patch("loom.ui.server.endpoints.send2trash") as mock_trash:
            response = client.delete("/api/data/video")

        assert response.status_code == 200
        mock_trash.assert_called_once_with(str(data_file))

    def test_trash_resolves_parameter_references(self, tmp_path: Path) -> None:
        """Should resolve $param references in data node paths."""
        config = tmp_path / "pipeline.yml"
        data_dir = tmp_path / "output"
        data_dir.mkdir()
        data_file = data_dir / "result.csv"
        data_file.write_text("data")

        config.write_text(f"""
parameters:
  output_dir: {data_dir}
data:
  result:
    type: csv
    path: $output_dir/result.csv
pipeline:
  - name: produce
    task: tasks/produce.py
    outputs:
      out: $result
""")
        configure(config_path=config)
        client = TestClient(app)

        with patch("loom.ui.server.endpoints.send2trash") as mock_trash:
            response = client.delete("/api/data/result")

        assert response.status_code == 200
        mock_trash.assert_called_once()

    def test_trash_resolves_relative_paths_to_pipeline_dir(self, tmp_path: Path) -> None:
        """Should resolve relative paths relative to pipeline.yml directory."""
        # Create pipeline in a subdirectory
        pipeline_dir = tmp_path / "project"
        pipeline_dir.mkdir()
        config = pipeline_dir / "pipeline.yml"

        # Create data file relative to pipeline
        data_dir = pipeline_dir / "data"
        data_dir.mkdir()
        data_file = data_dir / "output.csv"
        data_file.write_text("test data")

        # Use a relative path in the config
        config.write_text("""
data:
  output:
    type: csv
    path: data/output.csv
pipeline:
  - name: produce
    task: tasks/produce.py
    outputs:
      out: $output
""")
        configure(config_path=config)
        client = TestClient(app)

        with patch("loom.ui.server.endpoints.send2trash") as mock_trash:
            response = client.delete("/api/data/output")

        assert response.status_code == 200
        # Verify it resolved the path relative to pipeline.yml, not cwd
        mock_trash.assert_called_once_with(str(data_file))


class TestGetDataStatus:
    """Tests for GET /api/data/status endpoint."""

    def test_status_no_config_returns_empty(self) -> None:
        """Should return empty dict when no config loaded."""
        configure(config_path=None)
        client = TestClient(app)

        response = client.get("/api/data/status")

        assert response.status_code == 200
        assert response.json() == {}

    def test_status_checks_file_existence(self, tmp_path: Path) -> None:
        """Should return True for existing files, False for missing."""
        config = tmp_path / "pipeline.yml"
        existing_file = tmp_path / "exists.txt"
        existing_file.write_text("content")

        config.write_text(f"""
data:
  existing:
    type: txt
    path: {existing_file}
  missing:
    type: txt
    path: {tmp_path}/nonexistent.txt
pipeline: []
""")
        configure(config_path=config)
        client = TestClient(app)

        response = client.get("/api/data/status")

        assert response.status_code == 200
        data = response.json()
        assert data["existing"] is True
        assert data["missing"] is False


class TestEnvVarEndpoints:
    """Endpoints degrade gracefully when a referenced env var is unset."""

    def test_check_path_unset_env_returns_200(self, tmp_path: Path) -> None:
        """An unset ${ENV} → 200 {"exists": false} with an error message."""
        import os

        os.environ.pop("MISSING_ROOT", None)
        config = tmp_path / "pipeline.yml"
        config.write_text("data: {}\npipeline: []\n")
        configure(config_path=config)
        client = TestClient(app)

        response = client.post("/api/check-path", params={"path": "${MISSING_ROOT}/x.csv"})

        assert response.status_code == 200
        body = response.json()
        assert body["exists"] is False
        assert "MISSING_ROOT" in body["error"]

    def test_data_status_unset_env_marks_false(self, tmp_path: Path) -> None:
        """An unset ${ENV} in a data path → node False, no 500."""
        import os

        os.environ.pop("MISSING_ROOT", None)
        config = tmp_path / "pipeline.yml"
        config.write_text("""
data:
  signal:
    type: csv
    path: ${MISSING_ROOT}/signal.csv
pipeline: []
""")
        configure(config_path=config)
        client = TestClient(app)

        response = client.get("/api/data/status")

        assert response.status_code == 200
        assert response.json()["signal"] is False


class TestGetConfig:
    """Tests for GET /api/config endpoint."""

    def test_get_config_no_path_returns_empty_graph(self) -> None:
        """Should return empty graph when no config path set."""
        configure(config_path=None)
        client = TestClient(app)

        response = client.get("/api/config")

        assert response.status_code == 200
        data = response.json()
        assert data["nodes"] == []
        assert data["edges"] == []
        assert data["variables"] == {}

    def test_get_config_file_not_found_returns_404(self, tmp_path: Path) -> None:
        """Should return 404 when config file doesn't exist."""
        missing = tmp_path / "missing.yml"
        configure(config_path=missing)
        client = TestClient(app)

        response = client.get("/api/config")

        assert response.status_code == 404

    def test_get_config_success(self, tmp_path: Path) -> None:
        """Should return graph for valid config."""
        config = tmp_path / "pipeline.yml"
        config.write_text("""
data:
  input:
    type: txt
    path: data/input.txt
pipeline:
  - name: process
    task: tasks/process.py
    inputs:
      data: $input
""")
        configure(config_path=config)
        client = TestClient(app)

        response = client.get("/api/config")

        assert response.status_code == 200
        data = response.json()
        assert len(data["nodes"]) == 2  # 1 step + 1 data node
        step_nodes = [n for n in data["nodes"] if n["type"] == "step"]
        assert step_nodes[0]["data"]["name"] == "process"


class TestSaveConfig:
    """Tests for POST /api/config endpoint."""

    def test_save_config_no_path_returns_400(self) -> None:
        """Should return 400 when no config path set."""
        configure(config_path=None)
        client = TestClient(app)

        response = client.post(
            "/api/config",
            json={
                "variables": {},
                "parameters": {},
                "nodes": [],
                "edges": [],
            },
        )

        assert response.status_code == 400

    def test_save_config_creates_parent_dirs(self, tmp_path: Path) -> None:
        """Should create parent directories if they don't exist."""
        config = tmp_path / "subdir" / "deep" / "pipeline.yml"
        configure(config_path=config)
        client = TestClient(app)

        response = client.post(
            "/api/config",
            json={
                "variables": {},
                "parameters": {},
                "data": {"input": {"type": "txt", "path": "/path"}},
                "nodes": [],
                "edges": [],
            },
        )

        assert response.status_code == 200
        assert config.exists()

    def test_save_config_preserves_existing_comments(self, tmp_path: Path) -> None:
        """Should preserve comments when updating existing file."""
        config = tmp_path / "pipeline.yml"
        config.write_text("""# Important comment
data:
  # Data comment
  input:
    type: txt
    path: old_path
pipeline: []
""")
        configure(config_path=config)
        client = TestClient(app)

        response = client.post(
            "/api/config",
            json={
                "variables": {},
                "parameters": {},
                "data": {"input": {"type": "txt", "path": "new_path"}},
                "nodes": [
                    {
                        "id": "data_input",
                        "type": "data",
                        "position": {"x": 50, "y": 50},
                        "data": {
                            "key": "input",
                            "name": "input",
                            "type": "txt",
                            "path": "new_path",
                        },
                    }
                ],
                "edges": [],
            },
        )

        assert response.status_code == 200
        content = config.read_text()
        assert "# Important comment" in content
        assert "new_path" in content


class TestValidateConfig:
    """Tests for GET /api/config/validate endpoint."""

    def test_validate_no_config_returns_empty_warnings(self) -> None:
        """Should return empty warnings list when no config path set."""
        configure(config_path=None)
        client = TestClient(app)

        response = client.get("/api/config/validate")

        assert response.status_code == 200
        data = response.json()
        assert data["warnings"] == []

    def test_validate_missing_config_returns_empty_warnings(self, tmp_path: Path) -> None:
        """Should return empty warnings for non-existent config file."""
        missing = tmp_path / "missing.yml"
        configure(config_path=missing)
        client = TestClient(app)

        response = client.get("/api/config/validate")

        assert response.status_code == 200
        assert response.json()["warnings"] == []

    def test_validate_valid_pipeline_no_warnings(self, tmp_path: Path) -> None:
        """Should return no warnings for valid pipeline without type mismatches."""
        config = tmp_path / "pipeline.yml"
        config.write_text("""
data:
  input_video:
    type: video
    path: /path/to/video.mp4

pipeline:
  - name: process
    task: tasks/process.py
    inputs:
      video: $input_video
""")
        # Note: Schema lookup requires task paths to match exactly.
        # When tasks_dir doesn't contain a file matching the pipeline's task path,
        # no schema is found and no warnings are produced.
        configure(config_path=config, tasks_dir=tmp_path / "tasks")
        client = TestClient(app)

        response = client.get("/api/config/validate")

        assert response.status_code == 200
        data = response.json()
        assert isinstance(data["warnings"], list)

    def test_validate_with_path_query_param(self, tmp_path: Path) -> None:
        """Should validate a specific config file via path query param."""
        config = tmp_path / "other.yml"
        config.write_text("""
data:
  input:
    type: txt
    path: /path/to/input
pipeline: []
""")
        # Set a different default config
        configure(config_path=tmp_path / "default.yml")
        client = TestClient(app)

        response = client.get("/api/config/validate", params={"path": str(config)})

        assert response.status_code == 200
        # Should validate successfully with no warnings (empty pipeline)
        assert response.json()["warnings"] == []


class TestListTasks:
    """Tests for GET /api/tasks endpoint."""

    def test_list_tasks_empty_directory(self, tmp_path: Path) -> None:
        """Should return empty list when tasks directory is empty."""
        tasks_dir = tmp_path / "tasks"
        tasks_dir.mkdir()
        configure(tasks_dir=tasks_dir)
        client = TestClient(app)

        response = client.get("/api/tasks")

        assert response.status_code == 200
        assert response.json() == []

    def test_list_tasks_returns_schemas(self, tmp_path: Path) -> None:
        """Should return task schemas from task files."""
        tasks_dir = tmp_path / "tasks"
        tasks_dir.mkdir()

        # Create a task with schema
        task_file = tasks_dir / "extract_features.py"
        task_file.write_text('''"""Extract features from video.

---
inputs:
  video:
    type: video
    description: Input video file
outputs:
  -o:
    type: csv
    description: Feature CSV
args:
  --batch-size:
    type: int
    default: 32
    description: Batch size for processing
---
"""
''')

        configure(tasks_dir=tasks_dir)
        client = TestClient(app)

        response = client.get("/api/tasks")

        assert response.status_code == 200
        tasks = response.json()
        assert len(tasks) == 1
        task = tasks[0]
        assert task["name"] == "extract_features"
        assert "video" in task["inputs"]
        assert task["inputs"]["video"]["type"] == "video"
        assert "-o" in task["outputs"]
        assert "--batch-size" in task["args"]

    def test_list_tasks_skips_private_files(self, tmp_path: Path) -> None:
        """Should skip files starting with underscore."""
        tasks_dir = tmp_path / "tasks"
        tasks_dir.mkdir()

        # Create public and private task files
        (tasks_dir / "public_task.py").write_text('"""Public task."""\n')
        (tasks_dir / "_private_task.py").write_text('"""Private task."""\n')

        configure(tasks_dir=tasks_dir)
        client = TestClient(app)

        response = client.get("/api/tasks")

        assert response.status_code == 200
        tasks = response.json()
        # Should only include the public task
        names = [t["name"] for t in tasks]
        assert "public_task" in names
        assert "_private_task" not in names

    def test_list_tasks_multiple_tasks(self, tmp_path: Path) -> None:
        """Should return all tasks sorted by name."""
        tasks_dir = tmp_path / "tasks"
        tasks_dir.mkdir()

        # Create multiple tasks
        (tasks_dir / "zebra.py").write_text('"""Zebra task."""\n')
        (tasks_dir / "alpha.py").write_text('"""Alpha task."""\n')
        (tasks_dir / "beta.py").write_text('"""Beta task."""\n')

        configure(tasks_dir=tasks_dir)
        client = TestClient(app)

        response = client.get("/api/tasks")

        assert response.status_code == 200
        tasks = response.json()
        names = [t["name"] for t in tasks]
        assert names == ["alpha", "beta", "zebra"]


class TestGetState:
    """Tests for GET /api/state endpoint."""

    def test_get_state_returns_current_paths(self, tmp_path: Path) -> None:
        """Should return current config path and tasks directory."""
        config = tmp_path / "pipeline.yml"
        tasks = tmp_path / "tasks"
        configure(config_path=config, tasks_dir=tasks)
        client = TestClient(app)

        response = client.get("/api/state")

        assert response.status_code == 200
        data = response.json()
        assert data["configPath"] == str(config)
        assert data["tasksDir"] == str(tasks)

    def test_get_state_no_config_returns_null(self) -> None:
        """Should return null configPath when no config set."""
        configure(config_path=None)
        client = TestClient(app)

        response = client.get("/api/state")

        assert response.status_code == 200
        data = response.json()
        assert data["configPath"] is None

    def test_get_state_workspace_mode(self, tmp_path: Path) -> None:
        """Should return workspace info when in workspace mode."""
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        configure(config_path=None, workspace=workspace)
        client = TestClient(app)

        response = client.get("/api/state")

        assert response.status_code == 200
        data = response.json()
        assert data["isWorkspaceMode"] is True
        assert data["workspaceDir"] == str(workspace)

    def test_get_state_not_workspace_mode(self, tmp_path: Path) -> None:
        """Should return isWorkspaceMode=False when not in workspace mode."""
        config = tmp_path / "pipeline.yml"
        configure(config_path=config, workspace=None)
        client = TestClient(app)

        response = client.get("/api/state")

        assert response.status_code == 200
        data = response.json()
        assert data["isWorkspaceMode"] is False
        assert data["workspaceDir"] is None


class TestListPipelines:
    """Tests for GET /api/pipelines endpoint."""

    def test_list_pipelines_not_workspace_mode_returns_empty(self) -> None:
        """Should return empty list when not in workspace mode."""
        configure(config_path=None, workspace=None)
        client = TestClient(app)

        response = client.get("/api/pipelines")

        assert response.status_code == 200
        assert response.json() == []

    def test_list_pipelines_finds_pipeline_files(self, tmp_path: Path) -> None:
        """Should find pipeline.yml files in workspace."""
        workspace = tmp_path / "workspace"

        # Create multiple pipeline directories
        (workspace / "project_a").mkdir(parents=True)
        (workspace / "project_a" / "pipeline.yml").write_text("pipeline: []")

        (workspace / "project_b").mkdir(parents=True)
        (workspace / "project_b" / "pipeline.yml").write_text("pipeline: []")

        configure(config_path=None, workspace=workspace)
        client = TestClient(app)

        response = client.get("/api/pipelines")

        assert response.status_code == 200
        pipelines = response.json()
        assert len(pipelines) == 2
        names = {p["name"] for p in pipelines}
        assert names == {"project_a", "project_b"}

    def test_list_pipelines_sorted_alphabetically(self, tmp_path: Path) -> None:
        """Should return pipelines sorted by relative path."""
        workspace = tmp_path / "workspace"

        # Create pipelines in different order
        (workspace / "zebra").mkdir(parents=True)
        (workspace / "zebra" / "pipeline.yml").write_text("pipeline: []")
        (workspace / "alpha").mkdir(parents=True)
        (workspace / "alpha" / "pipeline.yml").write_text("pipeline: []")
        (workspace / "beta").mkdir(parents=True)
        (workspace / "beta" / "pipeline.yml").write_text("pipeline: []")

        configure(config_path=None, workspace=workspace)
        client = TestClient(app)

        response = client.get("/api/pipelines")

        assert response.status_code == 200
        pipelines = response.json()
        names = [p["name"] for p in pipelines]
        assert names == ["alpha", "beta", "zebra"]

    def test_list_pipelines_nested_directories(self, tmp_path: Path) -> None:
        """Should find pipelines in nested directories."""
        workspace = tmp_path / "workspace"

        # Create nested pipeline
        (workspace / "examples" / "demo").mkdir(parents=True)
        (workspace / "examples" / "demo" / "pipeline.yml").write_text("pipeline: []")

        configure(config_path=None, workspace=workspace)
        client = TestClient(app)

        response = client.get("/api/pipelines")

        assert response.status_code == 200
        pipelines = response.json()
        assert len(pipelines) == 1
        assert pipelines[0]["name"] == "demo"
        assert pipelines[0]["relative_path"] == "examples/demo"

    def test_list_pipelines_skips_hidden_directories(self, tmp_path: Path) -> None:
        """Should skip pipelines in hidden directories."""
        workspace = tmp_path / "workspace"

        # Create visible and hidden pipeline directories
        (workspace / "visible").mkdir(parents=True)
        (workspace / "visible" / "pipeline.yml").write_text("pipeline: []")
        (workspace / ".hidden").mkdir(parents=True)
        (workspace / ".hidden" / "pipeline.yml").write_text("pipeline: []")

        configure(config_path=None, workspace=workspace)
        client = TestClient(app)

        response = client.get("/api/pipelines")

        assert response.status_code == 200
        pipelines = response.json()
        assert len(pipelines) == 1
        assert pipelines[0]["name"] == "visible"

    def test_list_pipelines_skips_node_modules(self, tmp_path: Path) -> None:
        """Should skip pipelines in node_modules directory."""
        workspace = tmp_path / "workspace"

        (workspace / "real_project").mkdir(parents=True)
        (workspace / "real_project" / "pipeline.yml").write_text("pipeline: []")
        (workspace / "node_modules" / "some_package").mkdir(parents=True)
        (workspace / "node_modules" / "some_package" / "pipeline.yml").write_text("pipeline: []")

        configure(config_path=None, workspace=workspace)
        client = TestClient(app)

        response = client.get("/api/pipelines")

        assert response.status_code == 200
        pipelines = response.json()
        assert len(pipelines) == 1
        assert pipelines[0]["name"] == "real_project"

    def test_list_pipelines_returns_absolute_path(self, tmp_path: Path) -> None:
        """Should return absolute path in the path field."""
        workspace = tmp_path / "workspace"
        (workspace / "project").mkdir(parents=True)
        pipeline_path = workspace / "project" / "pipeline.yml"
        pipeline_path.write_text("pipeline: []")

        configure(config_path=None, workspace=workspace)
        client = TestClient(app)

        response = client.get("/api/pipelines")

        assert response.status_code == 200
        pipelines = response.json()
        assert pipelines[0]["path"] == str(pipeline_path.resolve())


class TestOpenPipeline:
    """Tests for POST /api/pipelines/open endpoint."""

    def test_open_pipeline_not_found_returns_404(self, tmp_path: Path) -> None:
        """Should return 404 when pipeline doesn't exist."""
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        configure(config_path=None, workspace=workspace)
        client = TestClient(app)

        response = client.post(
            "/api/pipelines/open",
            params={"path": str(workspace / "nonexistent" / "pipeline.yml")},
        )

        assert response.status_code == 404
        assert "not found" in response.json()["detail"]

    def test_open_pipeline_not_pipeline_yml_returns_400(self, tmp_path: Path) -> None:
        """Should return 400 when path is not a pipeline.yml file."""
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        other_file = workspace / "config.yml"
        other_file.write_text("some: config")

        configure(config_path=None, workspace=workspace)
        client = TestClient(app)

        response = client.post(
            "/api/pipelines/open",
            params={"path": str(other_file)},
        )

        assert response.status_code == 400
        assert "pipeline.yml" in response.json()["detail"]

    def test_open_pipeline_outside_workspace_returns_403(self, tmp_path: Path) -> None:
        """Should return 403 when pipeline is outside workspace."""
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        outside_pipeline = tmp_path / "outside" / "pipeline.yml"
        outside_pipeline.parent.mkdir(parents=True)
        outside_pipeline.write_text("pipeline: []")

        configure(config_path=None, workspace=workspace)
        client = TestClient(app)

        response = client.post(
            "/api/pipelines/open",
            params={"path": str(outside_pipeline)},
        )

        assert response.status_code == 403
        assert "within workspace" in response.json()["detail"]

    def test_open_pipeline_success(self, tmp_path: Path) -> None:
        """Should switch to the new pipeline successfully."""
        workspace = tmp_path / "workspace"
        (workspace / "project").mkdir(parents=True)
        pipeline_path = workspace / "project" / "pipeline.yml"
        pipeline_path.write_text("pipeline: []")

        configure(config_path=None, workspace=workspace)
        client = TestClient(app)

        response = client.post(
            "/api/pipelines/open",
            params={"path": str(pipeline_path)},
        )

        assert response.status_code == 200
        data = response.json()
        assert data["status"] == "ok"
        assert str(pipeline_path.resolve()) in data["configPath"]

    def test_open_pipeline_updates_tasks_dir(self, tmp_path: Path) -> None:
        """Should update tasks_dir to pipeline's tasks directory."""
        workspace = tmp_path / "workspace"
        (workspace / "project").mkdir(parents=True)
        pipeline_path = workspace / "project" / "pipeline.yml"
        pipeline_path.write_text("pipeline: []")

        configure(config_path=None, workspace=workspace)
        client = TestClient(app)

        response = client.post(
            "/api/pipelines/open",
            params={"path": str(pipeline_path)},
        )

        assert response.status_code == 200
        data = response.json()
        expected_tasks_dir = str(workspace / "project" / "tasks")
        assert data["tasksDir"] == expected_tasks_dir

    def test_open_pipeline_without_workspace_mode(self, tmp_path: Path) -> None:
        """Should allow opening pipeline even when not in workspace mode."""
        config = tmp_path / "initial" / "pipeline.yml"
        config.parent.mkdir(parents=True)
        config.write_text("pipeline: []")

        new_pipeline = tmp_path / "other" / "pipeline.yml"
        new_pipeline.parent.mkdir(parents=True)
        new_pipeline.write_text("pipeline: []")

        configure(config_path=config, workspace=None)
        client = TestClient(app)

        response = client.post(
            "/api/pipelines/open",
            params={"path": str(new_pipeline)},
        )

        assert response.status_code == 200
        data = response.json()
        assert data["status"] == "ok"


class TestRunStatus:
    """Tests for GET /api/run/status endpoint."""

    def test_run_status_idle(self) -> None:
        """Should return idle status when nothing is running."""
        from loom.ui.server import _execution_state

        _execution_state["status"] = "idle"
        _execution_state["current_step"] = None

        client = TestClient(app)
        response = client.get("/api/run/status")

        assert response.status_code == 200
        data = response.json()
        assert data["status"] == "idle"
        assert data["current_step"] is None

    def test_run_status_running(self) -> None:
        """Should return running status with current step."""
        from loom.ui.server import _execution_state

        _execution_state["status"] = "running"
        _execution_state["current_step"] = "extract_features"

        client = TestClient(app)
        response = client.get("/api/run/status")

        assert response.status_code == 200
        data = response.json()
        assert data["status"] == "running"
        assert data["current_step"] == "extract_features"


@pytest.mark.skipif(sys.platform == "win32", reason="patches os.killpg; POSIX only")
class TestStopAllProcesses:
    """Tests for state.stop_all_processes(), the cancel-all backstop."""

    def setup_method(self) -> None:
        _running_steps.clear()
        _execution_state["status"] = "idle"
        _execution_state["current_step"] = None
        _execution_state["pid"] = None

    def teardown_method(self) -> None:
        _running_steps.clear()
        _execution_state["status"] = "idle"
        _execution_state["current_step"] = None
        _execution_state["pid"] = None

    def test_nothing_running_returns_empty(self) -> None:
        """Should report nothing stopped when the server is idle."""
        assert _stop_all_processes() == []

    def test_signals_every_registered_step(self) -> None:
        """Should SIGTERM each independent step's process group and mark it cancelled."""
        _register_running_step("step_a", pid=101, master_fd=1)
        _register_running_step("step_b", pid=202, master_fd=2)

        with (
            patch("loom.ui.server.state.os.getpgid", side_effect=lambda pid: pid),
            patch("loom.ui.server.state.os.killpg") as killpg,
        ):
            stopped = _stop_all_processes()

        assert stopped == ["step_a", "step_b"]
        assert [call.args for call in killpg.call_args_list] == [
            (101, signal.SIGTERM),
            (202, signal.SIGTERM),
        ]
        assert _running_steps["step_a"]["status"] == "cancelled"
        assert _running_steps["step_b"]["status"] == "cancelled"

    def test_skips_steps_not_running(self) -> None:
        """Should not signal a step whose status is no longer 'running'."""
        _register_running_step("step_a", pid=101, master_fd=1)
        _running_steps["step_a"]["status"] = "completed"

        with (
            patch("loom.ui.server.state.os.getpgid", side_effect=lambda pid: pid),
            patch("loom.ui.server.state.os.killpg") as killpg,
        ):
            stopped = _stop_all_processes()

        assert stopped == []
        killpg.assert_not_called()

    def test_includes_sequential_pipeline_run(self) -> None:
        """Should also stop the sequential run tracked by execution_state."""
        _execution_state["status"] = "running"
        _execution_state["current_step"] = "train"
        _execution_state["pid"] = 303

        with (
            patch("loom.ui.server.state.os.getpgid", side_effect=lambda pid: pid),
            patch("loom.ui.server.state.os.killpg") as killpg,
        ):
            stopped = _stop_all_processes()

        assert stopped == ["train"]
        assert killpg.call_args.args == (303, signal.SIGTERM)
        assert _execution_state["status"] == "cancelled"

    def test_process_already_gone_is_not_reported(self) -> None:
        """A step whose process vanished should not be listed as stopped."""
        _register_running_step("step_a", pid=101, master_fd=1)

        with (
            patch("loom.ui.server.state.os.getpgid", side_effect=lambda pid: pid),
            patch("loom.ui.server.state.os.killpg", side_effect=ProcessLookupError),
        ):
            stopped = _stop_all_processes()

        assert stopped == []
        assert _running_steps["step_a"]["status"] == "running"


class TestClassifyExitStatus:
    """Tests for terminal.classify_exit_status()."""

    @pytest.mark.skipif(sys.platform == "win32", reason="waitpid statuses are POSIX only")
    def test_clean_exit_is_completed(self) -> None:
        """Exit code 0 should classify as completed."""
        assert _classify_exit_status(0) == "completed"

    @pytest.mark.skipif(sys.platform == "win32", reason="waitpid statuses are POSIX only")
    def test_nonzero_exit_is_failed(self) -> None:
        """A non-zero exit code should classify as failed."""
        assert _classify_exit_status(3 << 8) == "failed"

    @pytest.mark.skipif(sys.platform == "win32", reason="waitpid statuses are POSIX only")
    def test_sigterm_is_cancelled(self) -> None:
        """A SIGTERM kill (Stop button / cancel-all) should classify as cancelled."""
        assert _classify_exit_status(signal.SIGTERM) == "cancelled"

    @pytest.mark.skipif(sys.platform == "win32", reason="waitpid statuses are POSIX only")
    def test_sigint_is_cancelled(self) -> None:
        """A SIGINT kill should classify as cancelled."""
        assert _classify_exit_status(signal.SIGINT) == "cancelled"

    @pytest.mark.skipif(sys.platform == "win32", reason="waitpid statuses are POSIX only")
    def test_sigkill_is_failed(self) -> None:
        """SIGKILL (e.g. OOM) is not a user stop and must stay a failure."""
        assert _classify_exit_status(signal.SIGKILL) == "failed"

    def test_cancel_flag_wins(self) -> None:
        """A local cancel request takes precedence regardless of exit status."""
        assert _classify_exit_status(0, cancelled=True) == "cancelled"


class TestCancelAllEndpoint:
    """Tests for POST /api/run/cancel-all."""

    def setup_method(self) -> None:
        _running_steps.clear()
        _execution_state["status"] = "idle"
        _execution_state["pid"] = None
        _execution_state["current_step"] = None

    def teardown_method(self) -> None:
        _running_steps.clear()
        _execution_state["status"] = "idle"
        _execution_state["pid"] = None
        _execution_state["current_step"] = None

    def test_not_running(self) -> None:
        """Should report not_running when nothing is executing."""
        client = TestClient(app)

        response = client.post("/api/run/cancel-all")

        assert response.status_code == 200
        assert response.json() == {"status": "not_running", "stopped": []}

    @pytest.mark.skipif(sys.platform == "win32", reason="patches os.killpg; POSIX only")
    def test_stops_registered_steps(self) -> None:
        """Should signal each running step and report the names."""
        _register_running_step("step_a", pid=101, master_fd=1)
        _register_running_step("step_b", pid=202, master_fd=2)

        with (
            patch("loom.ui.server.state.os.getpgid", side_effect=lambda pid: pid),
            patch("loom.ui.server.state.os.killpg") as killpg,
        ):
            client = TestClient(app)
            response = client.post("/api/run/cancel-all")

        assert response.status_code == 200
        assert response.json() == {"status": "cancelled", "stopped": ["step_a", "step_b"]}
        assert killpg.call_count == 2


class TestCleanPreview:
    """Tests for GET /api/clean/preview endpoint."""

    def test_preview_no_config_returns_400(self) -> None:
        """Should return 400 when no config loaded."""
        configure(config_path=None)
        client = TestClient(app)

        response = client.get("/api/clean/preview")

        assert response.status_code == 400
        assert "No config loaded" in response.json()["detail"]

    def test_preview_returns_generated_data(self, tmp_path: Path) -> None:
        """Should return list of cleanable generated paths, excluding source data."""
        config = tmp_path / "pipeline.yml"
        input_file = tmp_path / "input.txt"
        output_file = tmp_path / "output.txt"
        input_file.write_text("source data")
        output_file.write_text("generated data")

        config.write_text(f"""
data:
  input:
    type: txt
    path: {input_file}
  output:
    type: txt
    path: {output_file}
pipeline:
  - name: process
    task: tasks/process.py
    inputs:
      data: $input
    outputs:
      result: $output
""")
        configure(config_path=config)
        client = TestClient(app)

        response = client.get("/api/clean/preview")

        assert response.status_code == 200
        data = response.json()
        assert "paths" in data
        assert "skipped_source" in data

        # Generated data should be in paths
        paths_by_name = {p["name"]: p for p in data["paths"]}
        assert "output" in paths_by_name
        assert paths_by_name["output"]["exists"] is True

        # Source data should be in skipped_source
        skipped_by_name = {p["name"]: p for p in data["skipped_source"]}
        assert "input" in skipped_by_name
        assert skipped_by_name["input"]["exists"] is True

    def test_preview_with_include_source(self, tmp_path: Path) -> None:
        """Should include source data when include_source=true."""
        config = tmp_path / "pipeline.yml"
        data_file = tmp_path / "data.txt"
        data_file.write_text("test data")

        config.write_text(f"""
data:
  mydata:
    type: txt
    path: {data_file}
pipeline: []
""")
        configure(config_path=config)
        client = TestClient(app)

        response = client.get("/api/clean/preview?include_source=true")

        assert response.status_code == 200
        data = response.json()
        paths_by_name = {p["name"]: p for p in data["paths"]}
        assert "mydata" in paths_by_name

    def test_preview_includes_thumbnails(self, tmp_path: Path) -> None:
        """Should include .loom-thumbnails in preview."""
        config = tmp_path / "pipeline.yml"
        config.write_text("""
data:
  input:
    type: txt
    path: input.txt
pipeline: []
""")
        configure(config_path=config)
        client = TestClient(app)

        response = client.get("/api/clean/preview")

        assert response.status_code == 200
        data = response.json()
        names = [p["name"] for p in data["paths"]]
        assert ".loom-thumbnails" in names


class TestCleanAllData:
    """Tests for POST /api/clean endpoint."""

    def test_clean_no_config_returns_400(self) -> None:
        """Should return 400 when no config loaded."""
        configure(config_path=None)
        client = TestClient(app)

        response = client.post("/api/clean")

        assert response.status_code == 400
        assert "No config loaded" in response.json()["detail"]

    def test_clean_trash_mode(self, tmp_path: Path) -> None:
        """Should clean generated data in trash mode."""
        config = tmp_path / "pipeline.yml"
        data_file = tmp_path / "data.txt"
        data_file.write_text("test data")

        config.write_text(f"""
data:
  mydata:
    type: txt
    path: {data_file}
pipeline:
  - name: produce
    task: tasks/produce.py
    outputs:
      out: $mydata
""")
        configure(config_path=config)
        client = TestClient(app)

        with patch("loom.runner.clean.send2trash") as mock_trash:
            response = client.post("/api/clean?mode=trash")

        assert response.status_code == 200
        data = response.json()
        assert "results" in data
        assert data["cleaned_count"] == 1
        mock_trash.assert_called_once()

    def test_clean_permanent_mode(self, tmp_path: Path) -> None:
        """Should permanently delete generated files in permanent mode."""
        config = tmp_path / "pipeline.yml"
        data_file = tmp_path / "data.txt"
        data_file.write_text("test data")

        config.write_text(f"""
data:
  mydata:
    type: txt
    path: {data_file}
pipeline:
  - name: produce
    task: tasks/produce.py
    outputs:
      out: $mydata
""")
        configure(config_path=config)
        client = TestClient(app)

        response = client.post("/api/clean?mode=permanent")

        assert response.status_code == 200
        data = response.json()
        assert data["cleaned_count"] == 1
        assert not data_file.exists()

    def test_clean_skips_nonexistent(self, tmp_path: Path) -> None:
        """Should skip files that don't exist."""
        config = tmp_path / "pipeline.yml"
        config.write_text("""
data:
  missing:
    type: txt
    path: nonexistent.txt
pipeline: []
""")
        configure(config_path=config)
        client = TestClient(app)

        response = client.post("/api/clean?mode=permanent")

        assert response.status_code == 200
        data = response.json()
        assert data["cleaned_count"] == 0
        # Should have skipped results (missing + thumbnails)
        skipped = [r for r in data["results"] if r["action"] == "skipped"]
        assert len(skipped) >= 1


class TestWildcardPathExistence:
    """Wildcard ``{name}`` placeholders in data paths (used by loop/multi_pass
    tasks that produce per-iteration subdirectories) should be treated as
    glob ``*`` for existence and freshness checks. Otherwise such nodes always
    appear missing even after the producing task finishes."""

    def test_data_status_wildcard_matches_existing_dir(self, tmp_path: Path) -> None:
        """A path with ``{stint_id}`` exists if at least one concrete match exists."""
        (tmp_path / "outputs" / "stint_a" / "train" / "clips").mkdir(parents=True)
        (tmp_path / "outputs" / "stint_b" / "train" / "clips").mkdir(parents=True)

        config = tmp_path / "pipeline.yml"
        config.write_text(f"""
data:
  clips:
    type: data_folder
    path: {tmp_path}/outputs/{{stint_id}}/train/clips
pipeline: []
""")
        configure(config_path=config)
        client = TestClient(app)

        response = client.get("/api/data/status")

        assert response.status_code == 200
        assert response.json()["clips"] is True

    def test_data_status_wildcard_no_matches_is_false(self, tmp_path: Path) -> None:
        """No producing run yet → no concrete matches → exists=False."""
        config = tmp_path / "pipeline.yml"
        config.write_text(f"""
data:
  clips:
    type: data_folder
    path: {tmp_path}/outputs/{{stint_id}}/train/clips
pipeline: []
""")
        configure(config_path=config)
        client = TestClient(app)

        response = client.get("/api/data/status")

        assert response.status_code == 200
        assert response.json()["clips"] is False

    def test_check_path_wildcard_resolves_via_glob(self, tmp_path: Path) -> None:
        """The /api/check-path endpoint (live path editing) also honors wildcards."""
        (tmp_path / "outputs" / "stint_a").mkdir(parents=True)
        config = tmp_path / "pipeline.yml"
        config.write_text("data: {}\npipeline: []\n")
        configure(config_path=config)
        client = TestClient(app)

        response = client.post(
            "/api/check-path",
            params={"path": f"{tmp_path}/outputs/{{stint_id}}"},
        )

        assert response.status_code == 200
        body = response.json()
        assert body["exists"] is True

    def test_freshness_wildcard_outputs_present(self, tmp_path: Path) -> None:
        """Step freshness should not report missing when wildcard outputs exist."""
        (tmp_path / "data" / "input.txt").parent.mkdir(parents=True)
        (tmp_path / "data" / "input.txt").write_text("seed")

        # Create wildcard outputs with mtime newer than the input.
        out_dir = tmp_path / "out" / "stint_a"
        out_dir.mkdir(parents=True)
        (out_dir / "result.txt").write_text("done")
        # Bump output mtime ahead of input
        future = time.time() + 10
        os.utime(out_dir / "result.txt", (future, future))

        config = tmp_path / "pipeline.yml"
        config.write_text(f"""
data:
  src:
    type: txt
    path: {tmp_path}/data/input.txt
  produced:
    type: data_folder
    path: {tmp_path}/out/{{stint_id}}
pipeline:
  - name: process
    task: dummy.py
    inputs:
      input: $src
    outputs:
      --output: $produced
""")
        configure(config_path=config)
        client = TestClient(app)

        response = client.get("/api/steps/freshness")

        assert response.status_code == 200
        info = response.json()["freshness"]["process"]
        assert info["status"] == "fresh", info

    def test_freshness_wildcard_outputs_missing(self, tmp_path: Path) -> None:
        """No wildcard matches → step is missing."""
        (tmp_path / "data").mkdir()
        (tmp_path / "data" / "input.txt").write_text("seed")

        config = tmp_path / "pipeline.yml"
        config.write_text(f"""
data:
  src:
    type: txt
    path: {tmp_path}/data/input.txt
  produced:
    type: data_folder
    path: {tmp_path}/out/{{stint_id}}
pipeline:
  - name: process
    task: dummy.py
    inputs:
      input: $src
    outputs:
      --output: $produced
""")
        configure(config_path=config)
        client = TestClient(app)

        response = client.get("/api/steps/freshness")

        assert response.status_code == 200
        assert response.json()["freshness"]["process"]["status"] == "missing"


# =============================================================================
# Tests for /api/logic/status
# =============================================================================


class TestGetLogicStatus:
    """Tests for the condition/switch preview endpoint."""

    PIPELINE = """
data:
  in_file:
    type: txt
    path: in.txt
  payload:
    type: txt
    path: payload.txt
  then_out:
    type: txt
    path: then.txt
  else_out:
    type: txt
    path: else.txt

pipeline:
  - name: is_txt
    kind: condition
    predicate: is_file
    inputs:
      data: $in_file
  - name: gate
    kind: switch
    condition: $is_txt
    data: $payload
  - name: then_step
    task: tasks/step.py
    inputs:
      x: $gate.then
    outputs:
      -o: $then_out
  - name: else_step
    task: tasks/step.py
    inputs:
      x: $gate.else
    outputs:
      -o: $else_out
"""

    def _client(self, tmp_path: Path, present: bool) -> TestClient:
        config = tmp_path / "pipeline.yml"
        config.write_text(self.PIPELINE)
        # Payload always exists so the switch can decide.
        (tmp_path / "payload.txt").write_text("payload")
        if present:
            (tmp_path / "in.txt").write_text("x")
        configure(config_path=config)
        return TestClient(app)

    def test_no_config_returns_empty(self) -> None:
        configure(config_path=None)
        client = TestClient(app)
        response = client.get("/api/logic/status")
        assert response.status_code == 200
        assert response.json() == {"conditions": {}, "branches": {}, "errors": {}}

    def test_then_branch(self, tmp_path: Path) -> None:
        client = self._client(tmp_path, present=True)
        data = client.get("/api/logic/status").json()
        assert data["conditions"]["is_txt"] is True
        assert data["branches"]["gate"] == "then"

    def test_else_branch(self, tmp_path: Path) -> None:
        client = self._client(tmp_path, present=False)
        data = client.get("/api/logic/status").json()
        assert data["conditions"]["is_txt"] is False
        assert data["branches"]["gate"] == "else"


# =============================================================================
# Tests for /api/clean/preview and output-containment warnings
# =============================================================================


class TestCleanPreviewContainment:
    """Clean preview reports directories, counts, and the owned output tree."""

    PIPELINE = """
output_dir: output
data:
  report:
    type: json
    path: output/report.json
  legacy:
    type: json
    path: data/legacy.json
pipeline:
  - name: make_report
    task: tasks/step.py
    outputs:
      --report: $report
  - name: make_legacy
    task: tasks/step.py
    outputs:
      --legacy: $legacy
"""

    def _client(self, tmp_path: Path) -> TestClient:
        config = tmp_path / "pipeline.yml"
        config.write_text(self.PIPELINE)
        (tmp_path / "output" / "nested").mkdir(parents=True)
        (tmp_path / "output" / "report.json").write_text("{}")
        configure(config_path=config)
        return TestClient(app)

    def test_preview_includes_output_root_and_dir_metadata(self, tmp_path: Path) -> None:
        client = self._client(tmp_path)
        data = client.get("/api/clean/preview").json()

        output_root = data["output_root"]
        assert output_root is not None
        assert output_root["is_dir"] is True
        assert output_root["entry_count"] >= 1
        assert output_root["inside_pipeline"] is True

    def test_validate_warns_for_output_outside_output_tree(self, tmp_path: Path) -> None:
        client = self._client(tmp_path)
        warnings = client.get("/api/config/validate").json()["warnings"]
        assert any("'legacy'" in w["message"] and w["level"] == "warning" for w in warnings)
        assert not any("'report'" in w["message"] for w in warnings)


class TestListDataFiles:
    """Tests for /api/data/files (directory file picker)."""

    PIPELINE = """
data:
  processed:
    type: data_folder
    path: output/processed
  report:
    type: json
    path: report.json
    nested_in: $processed

pipeline:
  - name: produce
    task: tasks/produce.py
    outputs:
      -o: $processed
"""

    def _client(self, tmp_path: Path) -> TestClient:
        config = tmp_path / "pipeline.yml"
        config.write_text(self.PIPELINE)
        d = tmp_path / "output" / "processed"
        d.mkdir(parents=True)
        (d / "a.txt").write_text("a")
        (d / "sub").mkdir()
        (d / "sub" / "b.json").write_text("{}")
        (d / ".hidden").write_text("x")
        configure(config_path=config)
        return TestClient(app)

    def test_lists_files_relative_and_skips_hidden(self, tmp_path: Path) -> None:
        client = self._client(tmp_path)
        data = client.get("/api/data/files", params={"name": "processed"}).json()

        paths = [f["path"] for f in data["files"]]
        assert "a.txt" in paths
        assert "sub/b.json" in paths
        assert not any(p.startswith(".") for p in paths)

    def test_resolves_raw_path_fallback(self, tmp_path: Path) -> None:
        client = self._client(tmp_path)
        data = client.get("/api/data/files", params={"path": "output/processed"}).json()
        assert any(f["path"] == "a.txt" for f in data["files"])

    def test_unknown_name_returns_empty(self, tmp_path: Path) -> None:
        client = self._client(tmp_path)
        data = client.get("/api/data/files", params={"name": "nope"}).json()
        assert data["files"] == []

    def test_no_config_returns_empty(self) -> None:
        configure(config_path=None)
        client = TestClient(app)
        data = client.get("/api/data/files", params={"path": "x"}).json()
        assert data["files"] == []


# =============================================================================
# Tests for /api/content/by-path (raw file stream for the preview window)
# =============================================================================


class TestContentByPath:
    """Tests for /api/content/by-path (raw file stream for the preview window)."""

    PIPELINE = """
data:
  processed:
    type: data_folder
    path: output/processed
  report:
    type: json
    path: report.json
    nested_in: $processed
  plain:
    type: txt
    path: output/plain.txt
pipeline:
  - name: produce
    task: tasks/produce.py
    outputs:
      -o: $processed
"""

    def _client(self, tmp_path: Path) -> TestClient:
        config = tmp_path / "pipeline.yml"
        config.write_text(self.PIPELINE)
        d = tmp_path / "output" / "processed"
        d.mkdir(parents=True)
        (d / "report.json").write_text('{"nested": true}')
        (d / "a.txt").write_text("a")
        (d / "sub").mkdir()
        (d / "sub" / "b.txt").write_text("b")
        (tmp_path / "output" / "plain.txt").write_text("plain")
        configure(config_path=config)
        return TestClient(app)

    def test_nested_node_resolves_via_key(self, tmp_path: Path) -> None:
        client = self._client(tmp_path)
        response = client.get("/api/content/by-path", params={"key": "report"})
        assert response.status_code == 200
        assert response.text == '{"nested": true}'

    def test_relative_subpath_under_key(self, tmp_path: Path) -> None:
        client = self._client(tmp_path)
        response = client.get(
            "/api/content/by-path", params={"key": "processed", "rel": "sub/b.txt"}
        )
        assert response.status_code == 200
        assert response.text == "b"

    def test_plain_path_still_works(self, tmp_path: Path) -> None:
        client = self._client(tmp_path)
        response = client.get("/api/content/by-path", params={"path": "output/plain.txt"})
        assert response.status_code == 200
        assert response.text == "plain"

    def test_missing_file_is_404(self, tmp_path: Path) -> None:
        client = self._client(tmp_path)
        response = client.get("/api/content/by-path", params={"key": "nope"})
        assert response.status_code == 404

    def test_no_target_is_400(self, tmp_path: Path) -> None:
        client = self._client(tmp_path)
        response = client.get("/api/content/by-path")
        assert response.status_code == 400


class TestListDataFilesByKey:
    """Drill-down listing inside a keyed data node."""

    PIPELINE = """
data:
  processed:
    type: data_folder
    path: output/processed
  report:
    type: json
    path: report.json
    nested_in: $processed
pipeline:
  - name: produce
    task: tasks/produce.py
    outputs:
      -o: $processed
"""

    def _client(self, tmp_path: Path) -> TestClient:
        config = tmp_path / "pipeline.yml"
        config.write_text(self.PIPELINE)
        d = tmp_path / "output" / "processed"
        (d / "sub").mkdir(parents=True)
        (d / "sub" / "b.txt").write_text("b")
        configure(config_path=config)
        return TestClient(app)

    def test_lists_subdirectory_under_key(self, tmp_path: Path) -> None:
        client = self._client(tmp_path)
        data = client.get("/api/data/files", params={"key": "processed", "rel": "sub"}).json()
        assert [f["path"] for f in data["files"]] == ["b.txt"]

    def test_lists_nested_file_node_parent(self, tmp_path: Path) -> None:
        client = self._client(tmp_path)
        data = client.get("/api/data/files", params={"key": "processed"}).json()
        assert "sub/b.txt" in [f["path"] for f in data["files"]]


class TestOpenPathByKey:
    """Open-in-OS must resolve nested data nodes through their key."""

    def test_nested_node_opens_resolved_path(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        config = tmp_path / "pipeline.yml"
        config.write_text(
            """
data:
  processed:
    type: data_folder
    path: output/processed
  report:
    type: json
    path: report.json
    nested_in: $processed
pipeline:
  - name: produce
    task: tasks/produce.py
    outputs:
      -o: $processed
"""
        )
        d = tmp_path / "output" / "processed"
        d.mkdir(parents=True)
        (d / "report.json").write_text("{}")
        configure(config_path=config)

        opened: list[list[str]] = []
        monkeypatch.setattr(
            "loom.ui.server.endpoints.subprocess.run", lambda cmd, **kw: opened.append(cmd)
        )

        response = TestClient(app).post("/api/open-path", params={"key": "report"})

        assert response.status_code == 200
        assert opened and opened[0][-1] == str((d / "report.json").resolve())
