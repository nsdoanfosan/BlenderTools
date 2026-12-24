import ast
import importlib.util
import os
import queue
from pathlib import Path
import sys
import types
import unittest
from unittest import mock


REPO_ROOT = Path(__file__).resolve().parents[1]
DEPENDENCIES_PATH = REPO_ROOT / "src" / "addons" / "send2ue" / "dependencies"
PACKAGE_NAME = "_send2ue_remote_execution_tests"
DEPENDENCIES_PACKAGE_NAME = f"{PACKAGE_NAME}.dependencies"


def _make_package(name, package_name=None):
    package = types.ModuleType(name)
    package.__path__ = []
    package.__package__ = package_name or name
    sys.modules[name] = package
    return package


def _load_dependency_module(name):
    module_name = f"{DEPENDENCIES_PACKAGE_NAME}.{name}"
    spec = importlib.util.spec_from_file_location(
        module_name,
        DEPENDENCIES_PATH / f"{name}.py",
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


_make_package(PACKAGE_NAME, package_name="send2ue")
_make_package(DEPENDENCIES_PACKAGE_NAME)
REMOTE_EXECUTION = _load_dependency_module("remote_execution")
UNREAL = _load_dependency_module("unreal")


class PhysicsAssetImportTests(unittest.TestCase):
    def configure(self, *, automatic=None, explicit='', loaded=None):
        importer = UNREAL.UnrealImportAsset.__new__(UNREAL.UnrealImportAsset)
        importer._asset_data = {'asset_path': '/Game/Tail/tail_collider'}
        importer._property_data = {'unreal_physics_asset_path': {'value': explicit}}
        if automatic is not None:
            importer._property_data['auto_create_physics_asset'] = {'value': automatic}
        importer._options = types.SimpleNamespace(create_physics_asset=True, physics_asset='stale')
        loader = mock.Mock(return_value=loaded)
        return importer, loader

    def test_disabled_automatic_mode_neither_looks_up_nor_creates_an_implicit_asset(self):
        importer, loader = self.configure(automatic=False)
        with mock.patch.object(UNREAL, 'unreal', types.SimpleNamespace(load_asset=loader), create=True):
            importer.set_physics_asset()
        loader.assert_not_called()
        self.assertFalse(importer._options.create_physics_asset)
        self.assertIsNone(importer._options.physics_asset)

    def test_explicit_asset_is_used_with_automatic_creation_disabled(self):
        asset = object()
        importer, loader = self.configure(automatic=False, explicit='/Game/Tail/PA_Tail', loaded=asset)
        with mock.patch.object(UNREAL, 'unreal', types.SimpleNamespace(load_asset=loader), create=True):
            importer.set_physics_asset()
        loader.assert_called_once_with('/Game/Tail/PA_Tail')
        self.assertFalse(importer._options.create_physics_asset)
        self.assertIs(importer._options.physics_asset, asset)

    def test_legacy_settings_keep_existing_reuse_or_creation_behavior(self):
        for asset in (None, object()):
            importer, loader = self.configure(loaded=asset)
            with self.subTest(asset=asset), mock.patch.object(UNREAL, 'unreal', types.SimpleNamespace(load_asset=loader), create=True):
                importer.set_physics_asset()
            loader.assert_called_once_with('/Game/Tail/tail_collider_PhysicsAsset')
            self.assertEqual(importer._options.create_physics_asset, asset is None)
            self.assertIs(importer._options.physics_asset, asset)

    def test_missing_explicit_asset_does_not_fall_back_to_automatic_creation(self):
        importer, loader = self.configure(automatic=True, explicit='/Game/Tail/Missing')
        with mock.patch.object(UNREAL, 'unreal', types.SimpleNamespace(load_asset=loader), create=True):
            with self.assertRaisesRegex(ValueError, 'Explicit Physics Asset is missing'):
                importer.set_physics_asset()
        loader.assert_called_once_with('/Game/Tail/Missing')
        self.assertFalse(importer._options.create_physics_asset)


class MorphThresholdTests(unittest.TestCase):
    def test_no_existing_morph_keeps_requested_threshold(self):
        self.assertEqual(
            UNREAL.UnrealImportAsset.preserved_morph_threshold(
                set(), {'NewMorph': .5}, .015),
            .015,
        )

    def test_reimport_updates_both_retained_settings_without_changing_other_fields(self):
        class Settings:
            def __init__(self,threshold):self.values={'morph_threshold_position':threshold,'recompute_normals':False}
            def get_editor_property(self,name):return self.values[name]
            def set_editor_property(self,name,value):self.values[name]=value
        retained,lod=Settings(.015),Settings(.015)
        mesh=types.SimpleNamespace(get_editor_property=lambda name:retained)
        subsystem=types.SimpleNamespace(get_lod_build_settings=lambda mesh,index:lod,
            set_lod_build_settings=lambda mesh,index,settings:None)
        fake=types.SimpleNamespace(SkeletalMeshEditorSubsystem=object(),get_editor_subsystem=lambda _:subsystem)
        with mock.patch.object(UNREAL,'unreal',fake,create=True):
            threshold=UNREAL.UnrealImportAsset.set_retained_morph_threshold(mesh,.0149517)
        self.assertEqual(retained.values['morph_threshold_position'],threshold)
        self.assertEqual(lod.values['morph_threshold_position'],threshold)
        self.assertFalse(lod.values['recompute_normals'])

    def test_reimport_never_raises_an_existing_lower_threshold(self):
        class Settings:
            def __init__(self,t):self.t=t
            def get_editor_property(self,_):return self.t
            def set_editor_property(self,_,v):self.t=v
        retained,lod=Settings(.001),Settings(.015)
        sub=types.SimpleNamespace(get_lod_build_settings=lambda *_:lod,set_lod_build_settings=lambda *_:None)
        fake=types.SimpleNamespace(SkeletalMeshEditorSubsystem=object(),get_editor_subsystem=lambda _:sub)
        with mock.patch.object(UNREAL,'unreal',fake,create=True):
            value=UNREAL.UnrealImportAsset.set_retained_morph_threshold(types.SimpleNamespace(get_editor_property=lambda _:retained),.0149)
        self.assertEqual(value,.001);self.assertEqual(lod.t,.001)

    def test_retains_existing_weak_morph_without_enabling_a_weaker_new_one(self):
        sizes={'Jaw_Down':.01496668998,'V_Wide':.01683337241,'Mouth_Up_Upper_L':.01487072185}
        threshold=UNREAL.UnrealImportAsset.preserved_morph_threshold({'Jaw_Down','V_Wide'},sizes,.015)
        self.assertGreater(threshold,sizes['Mouth_Up_Upper_L'])
        self.assertLess(threshold,sizes['Jaw_Down'])

    def test_lower_artist_threshold_is_retained(self):
        self.assertEqual(UNREAL.UnrealImportAsset.preserved_morph_threshold({'Blink'},{'Blink':1.0},.001),.001)

    def test_missing_or_nonfinite_existing_morph_stops_before_import(self):
        for sizes in ({},{'Blink':0.0},{'Blink':float('nan')}):
            with self.assertRaisesRegex(RuntimeError,'remove existing morphs: Blink'):
                UNREAL.UnrealImportAsset.preserved_morph_threshold({'Blink'},sizes,.015)

    def test_morph_that_stopped_moving_is_released_without_lowering_the_threshold(self):
        sizes={'Blink':1.0,'Jaw_Open':0.0,'Mouth_Frown_L':1.9e-5}
        names=set(sizes)
        self.assertEqual(UNREAL.UnrealImportAsset.still_morphs(names,sizes),{'Jaw_Open','Mouth_Frown_L'})
        self.assertEqual(UNREAL.UnrealImportAsset.preserved_morph_threshold(names,sizes,.015),.015)

    def test_source_without_any_motion_or_name_still_stops_before_import(self):
        for sizes in ({'Blink':0.0,'Jaw_Open':0.0},{'Blink':1.0}):
            with self.assertRaisesRegex(RuntimeError,'remove existing morphs'):
                UNREAL.UnrealImportAsset.preserved_morph_threshold({'Blink','Jaw_Open'},sizes,.015)


class FakeClock:
    def __init__(self):
        self.value = 0.0

    def monotonic(self):
        return self.value

    def sleep(self, seconds):
        self.value += seconds


class FakeRemoteExecution:
    def __init__(
        self,
        nodes_after_polls=1,
        open_error=None,
        command_error=None,
    ):
        self.nodes_after_polls = nodes_after_polls
        self.open_error = open_error
        self.command_error = command_error
        self.poll_count = 0
        self.start_calls = 0
        self.stop_calls = 0
        self.open_calls = 0
        self.close_calls = 0
        self.command_calls = 0
        self.probe_calls = 0
        self.fail_next_probe = False
        self.connected = False
        self._config = types.SimpleNamespace(
            multicast_group_endpoint=("239.0.0.1", 6766),
            multicast_bind_address="192.168.0.4",
            command_endpoint=("127.0.0.1", 6776),
        )

    @property
    def remote_nodes(self):
        self.poll_count += 1
        if (
            self.nodes_after_polls is not None
            and self.poll_count >= self.nodes_after_polls
        ):
            return [{"node_id": "unreal-node"}]
        return []

    def start(self):
        self.start_calls += 1

    def stop(self):
        self.stop_calls += 1

    def open_command_connection(self, node_id, timeout=5.0):
        self.open_calls += 1
        if self.open_error:
            raise self.open_error
        self.connected = True

    def close_command_connection(self):
        self.close_calls += 1
        self.connected = False

    def has_command_connection(self):
        return self.connected

    def run_command(self, command, unattended=False):
        if command == 'None' and unattended:
            self.probe_calls += 1
            if self.fail_next_probe:
                self.fail_next_probe = False
                raise ConnectionResetError('stale editor socket')
            return {'success': True, 'output': [], 'result': 'None'}
        self.command_calls += 1
        if self.command_error:
            raise self.command_error
        return {
            "output": [{"type": "Info", "output": "remote probe ok"}],
            "result": "None",
        }


class TestRemoteExecutionConfig(unittest.TestCase):
    def test_strict_transport_receipt_does_not_become_bootstrap_error(self):
        remote = FakeRemoteExecution()
        marker = '__WQ_NATIVE_RESULT__{"request_id": "test-id", "success": true}\r\n'
        with mock.patch.object(REMOTE_EXECUTION, 'RemoteExecution', return_value=remote), mock.patch.object(UNREAL.uuid, 'uuid4', return_value='test-id'):
            for command_output in ('', 'ordinary output\r\n'):
                with mock.patch.object(UNREAL, 'run_unreal_python_commands', return_value=command_output + marker):
                    self.assertEqual(UNREAL.run_commands(['pass'], strict=True), command_output)

    def test_multicast_bind_address_is_independent_from_command_endpoint(self):
        preferences = types.SimpleNamespace(
            multicast_ttl=1,
            multicast_group_endpoint="239.0.0.1:6766",
            multicast_bind_address="192.168.0.4",
            command_endpoint="127.0.0.1:6776",
        )
        bpy = types.ModuleType("bpy")
        bpy.context = types.SimpleNamespace(
            preferences=types.SimpleNamespace(
                addons={
                    "send2ue": types.SimpleNamespace(preferences=preferences),
                }
            )
        )

        with mock.patch.dict(sys.modules, {"bpy": bpy}):
            config = REMOTE_EXECUTION.RemoteExecutionConfig()

        self.assertEqual(config.multicast_bind_address, "192.168.0.4")
        self.assertEqual(config.command_endpoint, ("127.0.0.1", 6776))

    def test_blank_multicast_bind_address_keeps_legacy_command_host(self):
        preferences = types.SimpleNamespace(
            multicast_ttl=0,
            multicast_group_endpoint="239.0.0.1:6766",
            multicast_bind_address="",
            command_endpoint="127.0.0.1:6776",
        )
        bpy = types.ModuleType("bpy")
        bpy.context = types.SimpleNamespace(
            preferences=types.SimpleNamespace(
                addons={
                    "send2ue": types.SimpleNamespace(preferences=preferences),
                }
            )
        )

        with mock.patch.dict(sys.modules, {"bpy": bpy}):
            config = REMOTE_EXECUTION.RemoteExecutionConfig()

        self.assertEqual(config.multicast_bind_address, "127.0.0.1")


class TestRunUnrealPythonCommands(unittest.TestCase):
    def setUp(self):
        UNREAL.unreal_response = ""
        UNREAL.end_native_import_session()

    def tearDown(self):
        UNREAL.end_native_import_session()

    def test_manual_verified_import_uses_settle_timeout_and_resets(self):
        bpy = types.ModuleType('bpy')
        bpy.app = types.SimpleNamespace(driver_namespace={})
        bpy.context = types.SimpleNamespace(preferences=types.SimpleNamespace(
            addons={'send2ue': types.SimpleNamespace(
                preferences=types.SimpleNamespace(rpc_response_timeout=20))}))
        with mock.patch.dict(sys.modules, {'bpy': bpy}):
            UNREAL.begin_native_import_session()
            UNREAL.note_native_import_result({'asset_path': '/Game/Hair'}, ['/Game/Other.Other'])
            self.assertEqual(UNREAL._get_remote_execution_connection_timeout(), 5)
            UNREAL.note_native_import_result({'asset_path': '/Game/Hair'}, ['/Game/Hair.Hair'])
            remote_exec = FakeRemoteExecution(nodes_after_polls=80)
            clock = FakeClock()
            monotonic_patch, sleep_patch = self._clock_patches(clock)
            with monotonic_patch, sleep_patch:
                UNREAL.run_unreal_python_commands(remote_exec, ['pass'])
            self.assertGreater(clock.value, 5)
            self.assertEqual(remote_exec.command_calls, 1)
            UNREAL.end_native_import_session()
            self.assertEqual(UNREAL._get_remote_execution_connection_timeout(), 5)
            UNREAL.begin_native_import_session()
            self.assertEqual(UNREAL._get_remote_execution_connection_timeout(), 5)

    def _clock_patches(self, clock):
        return (
            mock.patch.object(UNREAL.time, "monotonic", clock.monotonic),
            mock.patch.object(UNREAL.time, "sleep", clock.sleep),
        )

    def test_discovers_editor_after_legacy_five_second_window(self):
        remote_exec = FakeRemoteExecution(nodes_after_polls=52)
        clock = FakeClock()
        monotonic_patch, sleep_patch = self._clock_patches(clock)

        with monotonic_patch, sleep_patch:
            response = UNREAL.run_unreal_python_commands(
                remote_exec,
                ["print('probe')"],
                connection_timeout=6.0,
                poll_interval=0.1,
            )

        self.assertEqual(response, "remote probe ok")
        self.assertGreater(clock.value, 5.0)
        self.assertEqual(remote_exec.command_calls, 1)
        self.assertEqual(remote_exec.stop_calls, 0)

    def test_run_commands_stops_session_once(self):
        remote_exec = FakeRemoteExecution()

        with mock.patch.object(
            REMOTE_EXECUTION,
            "RemoteExecution",
            return_value=remote_exec,
        ):
            response = UNREAL.run_commands(["print('probe')"])

        self.assertEqual(response, "remote probe ok")
        self.assertEqual(remote_exec.start_calls, 1)
        self.assertEqual(remote_exec.stop_calls, 1)

    def test_timeout_has_endpoint_diagnostics_and_stops_once(self):
        remote_exec = FakeRemoteExecution(nodes_after_polls=None)
        clock = FakeClock()
        monotonic_patch, sleep_patch = self._clock_patches(clock)

        with (
            monotonic_patch,
            sleep_patch,
            mock.patch.object(
                REMOTE_EXECUTION,
                "RemoteExecution",
                return_value=remote_exec,
            ),
            mock.patch.object(
                UNREAL,
                "REMOTE_EXECUTION_CONNECTION_TIMEOUT",
                0.3,
            ),
        ):
            with self.assertRaises(ConnectionError) as raised:
                UNREAL.run_commands(["print('probe')"])

        self.assertIn("bind=192.168.0.4", str(raised.exception))
        self.assertIn("discovered_nodes=0", str(raised.exception))
        self.assertEqual(remote_exec.start_calls, 1)
        self.assertEqual(remote_exec.stop_calls, 1)

    def test_connection_failure_preserves_original_cause(self):
        root_cause = RuntimeError("Unreal command socket stayed busy")
        remote_exec = FakeRemoteExecution(open_error=root_cause)
        clock = FakeClock()
        monotonic_patch, sleep_patch = self._clock_patches(clock)

        with monotonic_patch, sleep_patch:
            with self.assertRaises(ConnectionError) as raised:
                UNREAL.run_unreal_python_commands(
                    remote_exec,
                    ["print('probe')"],
                    connection_timeout=0.3,
                    poll_interval=0.1,
                )

        self.assertIs(raised.exception.__cause__, root_cause)
        self.assertGreater(remote_exec.close_calls, 0)

    def test_stale_readiness_socket_is_reconnected_before_dispatch(self):
        remote_exec = FakeRemoteExecution()
        remote_exec.fail_next_probe = True
        clock = FakeClock()
        monotonic_patch, sleep_patch = self._clock_patches(clock)
        with monotonic_patch, sleep_patch:
            result = UNREAL.run_unreal_python_commands(remote_exec, ["print('probe')"])
        self.assertEqual(result, 'remote probe ok')
        self.assertEqual(remote_exec.probe_calls, 2)
        self.assertEqual(remote_exec.open_calls, 2)
        self.assertEqual(remote_exec.command_calls, 1)

    def test_dispatched_command_is_not_retried(self):
        root_cause = RuntimeError("response socket closed")
        remote_exec = FakeRemoteExecution(command_error=root_cause)

        with self.assertRaises(ConnectionError) as raised:
            UNREAL.run_unreal_python_commands(
                remote_exec,
                ["print('probe')"],
                connection_timeout=0.3,
            )

        self.assertIs(raised.exception.__cause__, root_cause)
        self.assertEqual(remote_exec.command_calls, 1)

    def test_500_second_import_timeout_does_not_delay_missing_editor(self):
        bpy = types.ModuleType('bpy')
        bpy.context = types.SimpleNamespace(preferences=types.SimpleNamespace(
            addons={'send2ue': types.SimpleNamespace(
                preferences=types.SimpleNamespace(rpc_response_timeout=500))}))
        remote_exec = FakeRemoteExecution(nodes_after_polls=None)
        clock = FakeClock()
        monotonic_patch, sleep_patch = self._clock_patches(clock)
        with mock.patch.dict(sys.modules, {'bpy': bpy}), monotonic_patch, sleep_patch:
            with self.assertRaisesRegex(ConnectionError, 'No Unreal Editor responded'):
                UNREAL.run_unreal_python_commands(remote_exec, ['pass'])
        self.assertAlmostEqual(clock.value, 5.0)
        self.assertEqual(remote_exec.command_calls, 0)

    def test_followup_waits_for_known_native_import_to_settle_without_replaying_it(self):
        bpy = types.ModuleType('bpy')
        bpy.app = types.SimpleNamespace(driver_namespace={
            'send2ue_workstation_operation': types.SimpleNamespace(imported_count=1)})
        bpy.context = types.SimpleNamespace(preferences=types.SimpleNamespace(
            addons={'send2ue': types.SimpleNamespace(
                preferences=types.SimpleNamespace(rpc_response_timeout=20))}))
        remote_exec = FakeRemoteExecution(nodes_after_polls=80)
        clock = FakeClock()
        monotonic_patch, sleep_patch = self._clock_patches(clock)
        with mock.patch.dict(sys.modules, {'bpy': bpy}), monotonic_patch, sleep_patch:
            UNREAL.run_unreal_python_commands(remote_exec, ['pass'])
        self.assertGreater(clock.value, 5.0)
        self.assertLess(clock.value, 20.0)
        self.assertEqual(remote_exec.command_calls, 1)

    def test_nonfinite_settle_timeout_keeps_initial_discovery_bound(self):
        bpy = types.ModuleType('bpy')
        bpy.app = types.SimpleNamespace(driver_namespace={
            'send2ue_workstation_operation': types.SimpleNamespace(imported_count=1)})
        bpy.context = types.SimpleNamespace(preferences=types.SimpleNamespace(
            addons={'send2ue': types.SimpleNamespace(
                preferences=types.SimpleNamespace(rpc_response_timeout=float('inf')))}))
        remote_exec = FakeRemoteExecution(nodes_after_polls=None)
        clock = FakeClock()
        monotonic_patch, sleep_patch = self._clock_patches(clock)
        with mock.patch.dict(sys.modules, {'bpy': bpy}), monotonic_patch, sleep_patch:
            with self.assertRaisesRegex(ConnectionError, 'No Unreal Editor responded'):
                UNREAL.run_unreal_python_commands(remote_exec, ['pass'])
        self.assertAlmostEqual(clock.value, 5.0)
        self.assertEqual(remote_exec.command_calls, 0)

    def test_multiple_unresponsive_nodes_share_one_deadline(self):
        remote_exec = FakeRemoteExecution()
        clock = FakeClock()
        attempts = []

        def fail_open(node_id, timeout):
            attempts.append(timeout)
            clock.sleep(timeout)
            raise RuntimeError('No command callback')

        monotonic_patch, sleep_patch = self._clock_patches(clock)
        with (
            monotonic_patch, sleep_patch,
            mock.patch.object(FakeRemoteExecution, 'remote_nodes', new_callable=mock.PropertyMock,
                              return_value=[{'node_id': str(i)} for i in range(5)]),
            mock.patch.object(remote_exec, 'open_command_connection', side_effect=fail_open),
        ):
            with self.assertRaisesRegex(ConnectionError, 'was discovered'):
                UNREAL.run_unreal_python_commands(remote_exec, ['pass'], connection_timeout=2.5)
        self.assertEqual(attempts, [1.0, 1.0, 0.5])
        self.assertAlmostEqual(clock.value, 2.5)
        self.assertEqual(remote_exec.command_calls, 0)

    def test_start_failure_still_stops_session(self):
        remote_exec = FakeRemoteExecution()
        with (
            mock.patch.object(REMOTE_EXECUTION, 'RemoteExecution', return_value=remote_exec),
            mock.patch.object(remote_exec, 'start', side_effect=OSError('Invalid bind address')),
        ):
            with self.assertRaises(OSError):
                UNREAL.run_commands(['pass'])
        self.assertEqual(remote_exec.stop_calls, 1)


class TestCommandSocketDeadline(unittest.TestCase):
    def make_connection(self):
        config = types.SimpleNamespace(command_endpoint=('127.0.0.1', 0),
                                       command_response_timeout=500.0)
        return REMOTE_EXECUTION._RemoteExecutionCommandConnection(config, 'local', 'remote')

    def test_accept_timeout_is_clipped_to_remaining_budget(self):
        connection = self.make_connection()
        clock = FakeClock()
        listener = mock.Mock()
        connection._command_listen_socket = listener

        def timeout_accept():
            clock.sleep(listener.settimeout.call_args.args[0])
            raise TimeoutError()

        listener.accept.side_effect = timeout_accept
        with mock.patch.object(REMOTE_EXECUTION._time, 'monotonic', clock.monotonic):
            with self.assertRaisesRegex(RuntimeError, 'command socket connection'):
                connection._try_accept(mock.Mock(), timeout=1.25)
        self.assertEqual(listener.settimeout.call_args_list, [mock.call(1.0), mock.call(0.25)])
        self.assertEqual(clock.value, 1.25)

    def test_connected_command_keeps_long_import_response_timeout(self):
        connection = self.make_connection()
        listener, channel = mock.Mock(), mock.Mock()
        connection._command_listen_socket = listener
        listener.accept.return_value = (channel, ('127.0.0.1', 12345))
        connection._try_accept(mock.Mock(), timeout=0.2)
        channel.settimeout.assert_called_once_with(500.0)

    def test_failed_open_releases_sockets_and_does_not_appear_connected(self):
        remote_exec = REMOTE_EXECUTION.RemoteExecution(config=types.SimpleNamespace())
        remote_exec._broadcast_connection = mock.Mock()
        connection = mock.Mock()
        connection.open.side_effect = RuntimeError('No callback')
        with mock.patch.object(REMOTE_EXECUTION, '_RemoteExecutionCommandConnection',
                               return_value=connection):
            with self.assertRaises(RuntimeError):
                remote_exec.open_command_connection('remote', timeout=0.25)
        connection.close.assert_called_once_with(remote_exec._broadcast_connection)
        self.assertFalse(remote_exec.has_command_connection())

    def test_real_idle_listener_obeys_short_timeout_and_closes(self):
        connection = self.make_connection()
        broadcast = mock.Mock()
        started = REMOTE_EXECUTION._time.monotonic()
        try:
            with self.assertRaises(RuntimeError):
                connection.open(broadcast, timeout=0.2)
        finally:
            connection.close(broadcast)
        self.assertLess(REMOTE_EXECUTION._time.monotonic() - started, 1.0)
        self.assertIsNone(connection._command_listen_socket)
        self.assertIsNone(connection._command_channel_socket)

    def test_editor_exit_during_response_fails_without_waiting_for_import_timeout(self):
        connection = self.make_connection()
        connection._command_channel_socket = mock.Mock()
        connection._command_channel_socket.recv.return_value = b''
        with self.assertRaisesRegex(RuntimeError, 'valid response'):
            connection.run_command('pass', unattended=False, exec_mode='ExecuteFile')
        connection._command_channel_socket.recv.assert_called_once()


class TestFailedOperatorCleanup(unittest.TestCase):
    def test_lost_editor_cancels_queue_and_local_cleanup_does_not_reconnect(self):
        # Load the real operator class without registering Blender UI or importing
        # unrelated geometry exporters into this standalone network test suite.
        path = DEPENDENCIES_PATH.parent / 'operators.py'
        tree = ast.parse(path.read_text(encoding='utf-8'))
        operator_node = next(node for node in tree.body
                             if isinstance(node, ast.ClassDef) and node.name == 'Send2Ue')
        bpy = types.SimpleNamespace(types=types.SimpleNamespace(
            Operator=object, STATUSBAR_HT_header=mock.Mock()), context=mock.Mock(),
            props=types.SimpleNamespace(StringProperty=lambda **kwargs: None,
                                        BoolProperty=lambda **kwargs: None))
        namespace = {'bpy': bpy, 'os': os, 'unreal': UNREAL, 'utilities': mock.Mock()}
        exec(compile(ast.Module(body=[operator_node], type_ignores=[]), str(path), 'exec'), namespace)
        operator = object.__new__(namespace['Send2Ue'])
        operator.done = False
        operator.escape = False
        operator.timer = object()
        operator.max_step = 2
        operator.report = mock.Mock()
        operator.execution_queue = queue.Queue()
        failed_job = mock.Mock(side_effect=ConnectionError('Editor exited'))
        next_job = mock.Mock()
        for job in (failed_job, next_job):
            operator.execution_queue.put((job, (), {}, '{attribute}', 'asset', 'file'))
        operator.post_operation = mock.Mock(side_effect=lambda: UNREAL.run_commands(['save_assets()']))
        context = mock.Mock()
        context.window_manager.send2ue.asset_data = {'asset': {'file': 'hair.fbx'}}
        with (
            mock.patch.dict(os.environ, {'SEND2UE_DEV': ''}),
            mock.patch.object(REMOTE_EXECUTION, 'RemoteExecution') as remote_factory,
        ):
            result = operator.modal(context, types.SimpleNamespace(type='TIMER'))
        self.assertEqual(result, {'CANCELLED'})
        self.assertTrue(operator.execution_queue.empty())
        self.assertIsNone(operator.timer)
        self.assertTrue(operator.done)
        operator.post_operation.assert_called_once()
        operator.report.assert_called_once_with({'ERROR'}, 'Editor exited')
        context.window_manager.event_timer_remove.assert_called_once()
        next_job.assert_not_called()
        remote_factory.assert_not_called()


class TestRPCProbeTimeout(unittest.TestCase):
    def test_probe_transport_timeout_is_separate_from_normal_rpc_calls(self):
        spec = importlib.util.spec_from_file_location('rpc_client_timeout_test', DEPENDENCIES_PATH / 'rpc' / 'client.py')
        client = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(client)
        probe = client.RPCTransport(timeout=1.0)
        normal = client.RPCTransport()
        self.assertEqual(probe.make_connection('127.0.0.1:9998').timeout, 1.0)
        self.assertIsNone(normal.timeout)
        probe.close()
        normal.close()


if __name__ == "__main__":
    unittest.main()
