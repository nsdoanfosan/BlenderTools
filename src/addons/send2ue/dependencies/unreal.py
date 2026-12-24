# Copyright Epic Games, Inc. All Rights Reserved.

import os
import json
import math
import time
import sys
import inspect
import uuid
from contextlib import contextmanager
from xmlrpc.client import ProtocolError
from http.client import RemoteDisconnected

try:
    import unreal
except ModuleNotFoundError:
    pass

UNREAL_PORT = int(os.environ.get('UNREAL_PORT', 9998))

# use a different remap pairs when inside a container
if os.environ.get('TEST_ENVIRONMENT'):
    UNREAL_PORT = int(os.environ.get('UNREAL_PORT', 8998))

unreal_response = ''
_COMMAND_RECORDING_STACK = []
REMOTE_EXECUTION_CONNECTION_TIMEOUT = 5.0
REMOTE_EXECUTION_ATTEMPT_TIMEOUT = 1.0
REMOTE_EXECUTION_POLL_INTERVAL = 0.1
_NATIVE_IMPORT_SESSION = None


def begin_native_import_session():
    """Track verified imports for manual and coordinated Push Assets alike."""
    global _NATIVE_IMPORT_SESSION
    _NATIVE_IMPORT_SESSION = {'imported_count': 0}


def end_native_import_session():
    global _NATIVE_IMPORT_SESSION
    _NATIVE_IMPORT_SESSION = None


def note_native_import_result(asset_data, import_result):
    if _NATIVE_IMPORT_SESSION is None:
        return
    paths = import_result.get('imported_object_paths', []) if isinstance(import_result, dict) else import_result
    expected = str(asset_data.get('asset_path') or '').split('.', 1)[0].casefold()
    if expected and isinstance(paths, (list, tuple)) and expected in {
            str(path).split('.', 1)[0].casefold() for path in paths}:
        _NATIVE_IMPORT_SESSION['imported_count'] += 1


@contextmanager
def record_commands():
    """Capture extension Unreal command groups without contacting an editor."""
    command_groups = []
    _COMMAND_RECORDING_STACK.append(command_groups)
    try:
        yield command_groups
    finally:
        popped = _COMMAND_RECORDING_STACK.pop()
        if popped is not command_groups:
            raise RuntimeError('Send2UE Unreal command recorder stack mismatch.')


def get_response():
    """
    Gets the stdout produced by the remote python call.

    :return str: The stdout produced by the remote python command.
    """
    if unreal_response:
        full_output = []
        output = unreal_response.get('output')
        if output:
            full_output.append('\n'.join([line['output'] for line in output if line['type'] != 'Warning']))

        result = unreal_response.get('result')
        if result != 'None':
            full_output.append(result)

        return '\n'.join(full_output)
    return ''


def add_indent(commands, indent):
    """
    Adds an indent to the list of python commands.

    :param list commands: A list of python commands that will be run by unreal engine.
    :param str indent: A str of tab characters.
    :return str: A list of python commands that will be run by unreal engine.
    """
    indented_line = []
    for command in commands:
        for line in command.split('\n'):
            indented_line.append(f'{indent}{line}')

    return indented_line


def print_python(commands):
    """
    Prints the list of commands as formatted output for debugging and development.

    :param list commands: A list of python commands that will be run by unreal engine.
    """
    if os.environ.get('REMOTE_EXECUTION_SHOW_PYTHON'):
        dashes = '-' * 50
        label = 'Remote Execution'
        sys.stdout.write(f'{dashes}{label}{dashes}\n')

        # get the function name
        current_frame = inspect.currentframe()
        caller_frame = inspect.getouterframes(current_frame, 2)
        function_name = caller_frame[3][3]

        kwargs = caller_frame[3][0].f_locals
        kwargs.pop('commands', None)
        kwargs.pop('result', None)

        # write out the function name and its arguments
        sys.stdout.write(
            f'{function_name}(kwargs={json.dumps(kwargs, indent=2, default=lambda element: type(element).__name__)})\n')

        # write out the code with the lines numbers
        for index, line in enumerate(commands, 1):
            sys.stdout.write(f'{index} {line}\n')

        sys.stdout.write(f'{dashes}{"-" * len(label)}{dashes}\n')


def _get_remote_execution_connection_timeout():
    """Keep initial discovery short; allow known native imports to settle."""
    timeout = REMOTE_EXECUTION_CONNECTION_TIMEOUT
    try:
        import bpy
        operation = getattr(bpy.app, 'driver_namespace', {}).get('send2ue_workstation_operation')
        imported = (_NATIVE_IMPORT_SESSION or {}).get('imported_count', 0)
        if imported or (operation is not None and getattr(operation, 'imported_count', 0) > 0):
            preferences = bpy.context.preferences.addons['send2ue'].preferences
            settle_timeout = float(preferences.rpc_response_timeout)
            if math.isfinite(settle_timeout):
                timeout = max(timeout, settle_timeout)
    except (ImportError, AttributeError, KeyError, TypeError, ValueError):
        pass
    return timeout


def _remote_execution_endpoint_summary(remote_exec):
    config = getattr(remote_exec, '_config', None)
    if not config:
        return 'endpoints unavailable'
    return (
        f'multicast={getattr(config, "multicast_group_endpoint", "unknown")}, '
        f'bind={getattr(config, "multicast_bind_address", "unknown")}, '
        f'command={getattr(config, "command_endpoint", "unknown")}'
    )


def run_unreal_python_commands(
    remote_exec,
    commands,
    connection_timeout=None,
    poll_interval=REMOTE_EXECUTION_POLL_INTERVAL,
):
    """
    Finds the open unreal editor with remote connection enabled, and sends it python commands.

    :param object remote_exec: A RemoteExecution instance.
    :param list commands: A list of python commands that will be run by unreal engine.
    :param float connection_timeout: Maximum seconds to wait for discovery and a command connection.
    :param float poll_interval: Seconds between discovery polls.
    """
    print_python(commands)
    if connection_timeout is None:
        connection_timeout = _get_remote_execution_connection_timeout()
    connection_timeout = max(float(connection_timeout), 0.1)
    poll_interval = max(float(poll_interval), 0.01)
    deadline = time.monotonic() + connection_timeout
    discovered_node_ids = set()
    last_connection_error = None

    while True:
        for node in list(remote_exec.remote_nodes):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            node_id = node.get('node_id')
            if not node_id:
                continue
            discovered_node_ids.add(node_id)
            try:
                remote_exec.open_command_connection(
                    node_id,
                    timeout=min(REMOTE_EXECUTION_ATTEMPT_TIMEOUT, remaining),
                )
            except Exception as error:
                last_connection_error = error
                try:
                    remote_exec.close_command_connection()
                except Exception:
                    pass
                continue

            if not remote_exec.has_command_connection():
                continue

            # A socket accepted during a long editor build can already be
            # stale when the next import stage starts. Retry only a harmless
            # readiness roundtrip, never a possibly executed asset mutation.
            try:
                remote_exec.run_command('None', unattended=True)
            except Exception as error:
                last_connection_error = error
                try:
                    remote_exec.close_command_connection()
                except Exception:
                    pass
                continue

            try:
                global unreal_response
                unreal_response = remote_exec.run_command(
                    '\n'.join(commands),
                    unattended=False,
                )
            except Exception as error:
                raise ConnectionError(
                    'Connected to Unreal Remote Execution, but the Python '
                    'command failed. The command was not retried to avoid '
                    'running an import twice.'
                ) from error
            return get_response()

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(poll_interval, remaining))

    if discovered_node_ids:
        reason = (
            'Unreal Editor was discovered, but its command connection did not open. '
            'Wait for the editor to finish loading or importing, close modal dialogs, '
            'and retry. If this persists, check the Command Endpoint and firewall. '
        )
    else:
        reason = (
            'No Unreal Editor responded. Open the target project, wait for it to load, '
            'enable Python Remote Execution, and retry. Check the Multicast Group '
            'Endpoint and Multicast Bind Address if the editor is already open. '
        )
    message = (
        reason + f'Connection timed out after {connection_timeout:.1f}s '
        f'({_remote_execution_endpoint_summary(remote_exec)}; '
        f'discovered_nodes={len(discovered_node_ids)}).'
    )
    if last_connection_error:
        raise ConnectionError(message) from last_connection_error
    raise ConnectionError(message)


def run_commands(commands, strict=False):
    """
    Runs a list of python commands and returns the result of the output.

    :param list commands: A formatted string of python commands that will be run by unreal engine.
    :return str: The stdout produced by the remote python command.
    """
    if _COMMAND_RECORDING_STACK:
        _COMMAND_RECORDING_STACK[-1].append(list(commands))
        return ''

    from . import remote_execution

    # Only coordinated operations require an exact structured result. Keep the
    # existing manual output contract, including extension command recording.
    operation = None
    try:
        import bpy
        operation = getattr(bpy.app, 'driver_namespace', {}).get('send2ue_workstation_operation')
    except (ImportError, AttributeError):
        pass
    if operation is not None:
        operation.check()
        strict = True
    receipt_id = str(uuid.uuid4()) if strict else None

    # wrap the commands in a try except so that all exceptions can be logged in the output
    if strict:
        marker = '__WQ_NATIVE_RESULT__'
        commands = ['import json as _wq_json', 'try:'] + add_indent(commands, '\t') + [
            '\tprint(' + repr(marker) + ' + _wq_json.dumps({"request_id": ' + repr(receipt_id) + ', "success": True}))',
            'except BaseException as _wq_error:',
            '\tprint(' + repr(marker) + ' + _wq_json.dumps({"request_id": ' + repr(receipt_id) + ', "success": False, "error_type": type(_wq_error).__name__, "message": str(_wq_error)}))',
        ]
    else:
        commands = ['try:'] + add_indent(commands, '\t') + ['except Exception as error:', '\tprint(error)']

    # start a connection to the engine that lets you send python-commands.md strings
    remote_exec = remote_execution.RemoteExecution()

    # Send over the Python code and clean up the session exactly once. The
    # command itself is never retried after dispatch because imports are not
    # generally idempotent.
    try:
        remote_exec.start()
        output = run_unreal_python_commands(remote_exec, commands)
        if strict:
            receipt = None
            for line in output.splitlines():
                if line.startswith(marker):
                    try:
                        candidate = json.loads(line[len(marker):])
                    except (ValueError, TypeError):
                        continue
                    if isinstance(candidate, dict) and candidate.get('request_id') == receipt_id:
                        receipt = candidate
            if receipt is None:
                raise RuntimeError('Unreal command returned no matching native execution receipt')
            if receipt.get('success') is not True:
                raise RuntimeError('Unreal native command failed: ' + str(receipt.get('error_type') or '') + ': ' + str(receipt.get('message') or ''))
            # Preserve the stdout contract: bootstrap callers treat any output
            # as an error. A validated transport receipt is not command output.
            output = ''.join(
                line for line in output.splitlines(keepends=True)
                if not line.startswith(marker)
            )
        return output
    finally:
        remote_exec.stop()


def is_connected():
    """
    Checks the rpc server connection
    """
    try:
        from .rpc import client
        rpc_client = client.RPCClient(port=UNREAL_PORT, timeout=1.0)
        with rpc_client.proxy as proxy:
            return proxy.is_running()
    except (OSError, RemoteDisconnected, ProtocolError):
        return False


def set_rpc_env(key, value):
    """
    Sets an env value on the unreal RPC server.
    """
    from .rpc import client
    rpc_client = client.RPCClient(port=UNREAL_PORT)
    rpc_client.proxy.set_env(key, value)


def bootstrap_unreal_with_rpc_server():
    """
    Bootstraps the running unreal editor with the unreal rpc server if it doesn't already exist.
    """
    if not os.environ.get('TEST_ENVIRONMENT'):
        if not is_connected():
            import bpy
            from .. import __package__ as base_package
            rpc_response_timeout = bpy.context.preferences.addons[base_package].preferences.rpc_response_timeout
            dependencies_path = os.path.dirname(__file__)
            result = run_commands(
                [
                    'import sys',
                    'import os',
                    'import threading',
                    'for thread in threading.enumerate():',
                    '\tif thread.name =="UnrealRPCServer":',
                    '\t\tthread.kill()',
                    f'os.environ["RPC_TIME_OUT"] = "{rpc_response_timeout}"',
                    f'sys.path.append(r"{dependencies_path}")',
                    'from rpc import unreal_server',
                    'rpc_server = unreal_server.RPCServer()',
                    'rpc_server.start(threaded=True)',
                ]
            )
            if result:
                raise ConnectionError(result)


class Unreal:
    @staticmethod
    def get_value(value, unreal_type=None):
        """
        Gets the value as an unreal type.

        :param Any value: A value that can be any generic python type.
        :param str unreal_type: The name of an unreal type.
        :return Any: The converted unreal value.
        """
        if unreal_type == 'Array':
            if isinstance(value, str):
                value = value.split(',')

            if value:
                array = unreal.Array(type(value[0]))
                for element in value:
                    array.append(element)
                return array

        elif unreal_type == 'Int32Interval':
            int_32_interval = unreal.Int32Interval()
            int_32_interval.set_editor_property("min", value[0])
            int_32_interval.set_editor_property("max", value[1])
            return int_32_interval

        elif unreal_type == 'Vector':
            return unreal.Vector(x=value[0], y=value[1], z=value[2])

        elif unreal_type == 'Rotator':
            return unreal.Rotator(roll=value[0], pitch=value[1], yaw=value[2])

        elif unreal_type == 'Color':
            return unreal.Color(r=value[0], g=value[1], b=value[2], a=value[3])

        elif unreal_type == 'Name':
            return unreal.Name(value)

        elif unreal_type == 'SoftObjectPath':
            return unreal.SoftObjectPath(path_string=value)

        elif unreal_type == 'Enum':
            enum_value = unreal
            for attribute in value.split('.')[1:]:
                enum_value = getattr(enum_value, attribute)
            return enum_value

        elif unreal_type == 'Asset':
            if value:
                return Unreal.get_asset(value)
            else:
                return None
        else:
            return value

    @staticmethod
    def get_asset(asset_path):
        """
        Adds the commands that load an unreal asset.

        :param str asset_path: The unreal project path of an asset.
        :return str: A list of python commands that will be run by unreal engine.
        """
        asset = unreal.load_asset(asset_path)
        if not asset:
            raise RuntimeError(f"The {asset_path} does not exist in the project!")
        return asset

    @staticmethod
    def get_component_handles(blueprint_asset_path):
        """
        Gets all subobject data handles of a blueprint asset.

        :param str blueprint_asset_path: The unreal path to the blueprint asset.
        :return list(subobjectDataHandle) data_handle: A list of subobject data handles within the blueprint asset.
        """
        subsystem = unreal.get_engine_subsystem(unreal.SubobjectDataSubsystem)

        blueprint_asset = unreal.load_asset(blueprint_asset_path)
        subobject_data_handles = subsystem.k2_gather_subobject_data_for_blueprint(blueprint_asset)
        return subobject_data_handles

    @staticmethod
    def get_groom_handle(component_handles, binding_asset_path, groom_asset_path):
        """
        Gets the subobject data handle of a groom component from a list of component handles that contains assets drawn
        from binding_asset_path and groom_asset_path.

        :param str component_handles: A list of component handles.
        :param str binding_asset_path: The path to the unreal binding asset.
        :param str groom_asset_path: The path to the unreal groom asset.
        :return subobjectDataHandle data_handle: The subobject data handle of the groom component.
        """
        bp_subobject_library = unreal.SubobjectDataBlueprintFunctionLibrary

        for data_handle in component_handles:
            subobject = bp_subobject_library.get_object(bp_subobject_library.get_data(data_handle))
            if type(subobject) == unreal.GroomComponent:
                has_groom = subobject.get_editor_property('groom_asset') == unreal.load_asset(groom_asset_path)
                has_binding = subobject.get_editor_property('binding_asset') == unreal.load_asset(binding_asset_path)
                if has_groom and has_binding:
                    return data_handle
        return None

    @staticmethod
    def get_skeletal_mesh_handle(component_handles, mesh_asset_path):
        """
        Gets the subobject data handle of a skeletal mesh component from a list of component handles that contains
        asset drawn from mesh_asset_path.

        :param str component_handles: A list of component handles.
        :param str mesh_asset_path: The path to the unreal mesh asset.
        :return subobjectDataHandle data_handle: The subobject data handle of the skeletal mesh component.
        """
        bp_subobject_library = unreal.SubobjectDataBlueprintFunctionLibrary

        for data_handle in component_handles:
            subobject = bp_subobject_library.get_object(bp_subobject_library.get_data(data_handle))
            if type(subobject) == unreal.SkeletalMeshComponent:
                if subobject.get_skeletal_mesh_asset() == unreal.load_asset(mesh_asset_path):
                    return data_handle
        return None

    @staticmethod
    def get_bone_pose_for_frame(anim_sequence, bone_name, frame, extract_root_motion):
        """
        Gets the local transform of the bone at the specified frame in the anim sequence.


        :param object anim_sequence: An unreal anim sequence object.
        :param str bone_name: A bone name.
        :param float frame: The frame to get the transform at.
        :param bool extract_root_motion: Whether to include root motion in the returned transform.
        :returns: A transform.
        :rtype: unreal.Transform
        """
        pose_options = unreal.AnimPoseEvaluationOptions()
        pose_options.set_editor_property('extract_root_motion', extract_root_motion)
        pose = unreal.AnimPoseExtensions.get_anim_pose_at_frame(anim_sequence, frame, pose_options)
        return unreal.AnimPoseExtensions.get_bone_pose(pose, bone_name)

    @staticmethod
    def set_settings(property_group, data_object):
        """
        Sets a group of properties onto an unreal object.

        :param dict property_group: A dictionary of properties and their data.
        :param object data_object: A object.
        """
        for attribute, data in property_group.items():
            value = Unreal.get_value(
                value=data.get('value'),
                unreal_type=data.get('unreal_type'),
            )
            try:
                data_object.set_editor_property(attribute, value)
            except Exception:
                if attribute != 'build_nanite':
                    raise
        return data_object

    @staticmethod
    def is_parent_component_of_child(parent_data_handle, child_data_handle):
        """
        Checks to see if the component associated with child_data_handle is parented under a component associated with
        parent_data_handle.

        :param subobjectDataHandle parent_data_handle: The unreal handle of the parent component.
        :param subobjectDataHandle child_data_handle: The unreal handle of the child component.
        :return bool: Whether or not the child_data_handle is a child of parent_data_handle.
        """
        bp_subobject_library = unreal.SubobjectDataBlueprintFunctionLibrary
        child_data = bp_subobject_library.get_data(child_data_handle)
        return bp_subobject_library.is_attached_to(child_data, parent_data_handle)

    @staticmethod
    def object_attributes_to_dict(object_instance):
        """
        Converts the attributes of the given python object to a dictionary.

        :param object object_instance: A object instance.
        :return dict: A dictionary of attributes and values.
        """
        data = {}
        if object_instance:
            for attribute in dir(object_instance):
                value = getattr(object_instance, attribute)
                if isinstance(value, (bool, str, float, int, list)) and not attribute.startswith("_"):
                    data[attribute] = getattr(object_instance, attribute)
        return data

    @staticmethod
    def create_asset(asset_path, asset_class=None, asset_factory=None, unique_name=True):
        """
        Creates a new unreal asset.

        :param str asset_path: The project path to the asset.
        :param type(Class) asset_class: The unreal asset class.
        :param Factory asset_factory: The unreal factory.
        :param bool unique_name: Whether or not the check if the name is unique before creating the asset.
        """
        asset_tools = unreal.AssetToolsHelpers.get_asset_tools()
        if unique_name:
            asset_path, _ = asset_tools.create_unique_asset_name(
                base_package_name=asset_path,
                suffix=''
            )
        path, name = asset_path.rsplit("/", 1)
        return asset_tools.create_asset(
            asset_name=name,
            package_path=path,
            asset_class=asset_class,
            factory=asset_factory
        )

    @staticmethod
    def create_binding_asset(groom_asset_path, mesh_asset_path):
        """
        Creates a groom binding asset.

        :param str groom_asset_path: The unreal asset path to the imported groom asset.
        :param str mesh_asset_path: The unreal asset path to the associated mesh asset.
        :return str binding_asset_path: The unreal asset path to the created binding asset.
        """
        mesh_asset = Unreal.get_asset(mesh_asset_path)

        # only create binding asset if the particle system's mesh asset is a skeletal mesh
        if mesh_asset.__class__.__name__ == 'SkeletalMesh':
            groom_asset = Unreal.get_asset(groom_asset_path)

            binding_asset_path = f'{groom_asset_path}_{mesh_asset.get_name()}_Binding'
            temp_asset_path = f'{binding_asset_path}_Temp'

            # renames the existing binding asset (one that had the same name) that will be consolidated
            existing_binding_asset = unreal.load_asset(binding_asset_path)
            if existing_binding_asset:
                unreal.EditorAssetLibrary.rename_asset(
                    binding_asset_path,
                    temp_asset_path
                )

            # create the binding asset
            groom_binding_asset = Unreal.create_asset(
                binding_asset_path,
                unreal.GroomBindingAsset,
                unreal.GroomBindingFactory(),
                False
            )

            # source groom asset and target skeletal mesh for the binding asset
            groom_binding_asset.set_editor_property('target_skeletal_mesh', mesh_asset)
            groom_binding_asset.set_editor_property('groom', groom_asset)

            # if a previous version of the binding asset exists, consolidate all references with new asset
            if existing_binding_asset:
                unreal.EditorAssetLibrary.consolidate_assets(groom_binding_asset, [existing_binding_asset])
                unreal.EditorAssetLibrary.delete_asset(temp_asset_path)

            return binding_asset_path

    @staticmethod
    def configure_groom_from_blender_preview(groom_asset, asset_data):
        """Apply Blender preview width/taper/material values to an imported Groom."""
        default_material_path = '/Game/Material/Groom/M_UE_Groom_HairTool_Preview'
        material_path = asset_data.get(
            '_ue_groom_material_path',
            default_material_path,
        )
        source_material_path = '/HairStrands/Materials/HairDefaultMaterial'
        material = unreal.load_asset(material_path)
        if not material:
            material = unreal.EditorAssetLibrary.duplicate_asset(
                source_material_path,
                material_path,
            )
        if not material:
            raise RuntimeError(
                f'Could not create Groom material {material_path} from {source_material_path}.'
            )

        # The default bridge material consumes the attributes exported by the
        # Blender Hair Tool adapter.  Never rebuild an explicitly selected user
        # material: it may contain a hand-authored graph that Send to Unreal
        # does not own.
        if material_path == default_material_path:
            graph_version = 'HairToolAttributes_v1'
            version_tag = 'Send2UEGroomGraphVersion'
            current_version = unreal.EditorAssetLibrary.get_metadata_tag(
                material,
                version_tag,
            )
            if current_version != graph_version:
                unreal.MaterialEditingLibrary.delete_all_material_expressions(material)
                hair_attributes = unreal.MaterialEditingLibrary.create_material_expression(
                    material,
                    unreal.MaterialExpressionHairAttributes,
                    -360,
                    0,
                )
                hair_attributes.set_editor_property(
                    'desc',
                    'Hair Tool evaluated Base->Root->Tip->SystemColor, roughness and AO',
                )
                for output_name, material_property in (
                    ('BaseColor', unreal.MaterialProperty.MP_BASE_COLOR),
                    ('Roughness', unreal.MaterialProperty.MP_ROUGHNESS),
                    ('AO', unreal.MaterialProperty.MP_AMBIENT_OCCLUSION),
                ):
                    unreal.MaterialEditingLibrary.connect_material_property(
                        hair_attributes,
                        output_name,
                        material_property,
                    )
                material.set_editor_property(
                    'shading_model',
                    unreal.MaterialShadingModel.MSM_HAIR,
                )
                material.set_editor_property('two_sided', True)
                material.set_editor_property('used_with_hair_strands', True)
                unreal.EditorAssetLibrary.set_metadata_tag(
                    material,
                    version_tag,
                    graph_version,
                )
                unreal.MaterialEditingLibrary.recompile_material(material)

        slot_name = material_path.rsplit('/', 1)[-1]
        material_group = unreal.HairGroupsMaterial()
        material_group.set_editor_property('slot_name', slot_name)
        material_group.set_editor_property('material', material)
        groom_asset.set_editor_property('hair_groups_materials', [material_group])

        hair_width = asset_data.get('_ue_groom_hair_width_cm')
        root_scale = asset_data.get('_ue_groom_root_scale')
        tip_scale = asset_data.get('_ue_groom_tip_scale')
        rendering_groups = list(groom_asset.get_editor_property('hair_groups_rendering'))
        for rendering_group in rendering_groups:
            geometry = rendering_group.get_editor_property('geometry_settings')
            if hair_width is not None:
                geometry.set_editor_property('hair_width', float(hair_width))
                geometry.set_editor_property('hair_width_override', True)
            if root_scale is not None:
                geometry.set_editor_property('hair_root_scale', float(root_scale))
            if tip_scale is not None:
                geometry.set_editor_property('hair_tip_scale', float(tip_scale))
            rendering_group.set_editor_property('geometry_settings', geometry)
        groom_asset.set_editor_property('hair_groups_rendering', rendering_groups)

        unreal.EditorAssetLibrary.save_loaded_asset(material, only_if_is_dirty=False)
        return material.get_path_name()

    @staticmethod
    def create_blueprint_asset(blueprint_asset_path):
        """
        Creates a blueprint asset at the specified path.
        :param str blueprint_asset_path: The unreal path where the blueprint asset will be created.
        :return object(Blueprint): The blueprint asset created.
        """
        bp_factory = unreal.BlueprintFactory()
        bp_factory.set_editor_property("parent_class", unreal.Actor)

        return Unreal.create_asset(blueprint_asset_path, None, bp_factory, False)

    @staticmethod
    def create_blueprint_component(blueprint_asset, parent_handle, component_class, component_name='untitled_component'):
        """
        Creates a blueprint component for a blueprint asset.

        :param object(Blueprint) blueprint_asset: The blueprint context for the component to be created.
        :param SubobjectDataHandle parent_handle: The parent handle of the new component.
        :param type(Class) component_class: The class of the new subobject (component) that will be created.
        :param str component_name: The unreal path where the blueprint asset will be created.
        :return object(component), sub_handle: The component and its data handle.
        """
        subsystem = unreal.get_engine_subsystem(unreal.SubobjectDataSubsystem)
        # add sub object
        sub_handle, fail_reason = subsystem.add_new_subobject(
            unreal.AddNewSubobjectParams(
                parent_handle=parent_handle,
                new_class=component_class,
                blueprint_context=blueprint_asset)
        )

        if not fail_reason.is_empty():
            raise Exception("ERROR from sub_object_subsystem.add_new_subobject: {fail_reason}")

        # Need futher investigation to whether attach_subobject call is actually necessary
        subsystem.attach_subobject(parent_handle, sub_handle)
        subsystem.rename_subobject(handle=sub_handle, new_name=unreal.Text(component_name))

        bp_subobject_library = unreal.SubobjectDataBlueprintFunctionLibrary
        component = bp_subobject_library.get_object(bp_subobject_library.get_data(sub_handle))

        return component, sub_handle

    @staticmethod
    def create_blueprint_for_groom(groom_asset_path, mesh_asset_path, binding_asset_path):
        """
        Creates a blueprint asset with a skeletal mesh component that has a child groom component populated by a
        groom asset and binding asset.

        :param dict groom_asset_path: The unreal asset path to the imported groom asset.
        :param str mesh_asset_path: The unreal asset path to the associated mesh asset.
        :param str binding_asset_path: The unreal asset path to the created binding asset.
        :return str blueprint_asset_path: The unreal path to the blueprint asset.
        """
        groom_asset_name = groom_asset_path.split('/')[-1]
        mesh_asset_name = mesh_asset_path.split('/')[-1]

        blueprint_asset_path = f'{mesh_asset_path}_BP'

        # Todo figure out why create blueprint in None sometimes on linux
        blueprint_asset = Unreal.create_blueprint_asset(blueprint_asset_path)
        subsystem = unreal.get_engine_subsystem(unreal.SubobjectDataSubsystem)
        root_handles = subsystem.k2_gather_subobject_data_for_blueprint(context=blueprint_asset) or []

        if root_handles:
            skeletal_comp, skeletal_comp_handle = Unreal.create_blueprint_component(
                blueprint_asset,
                root_handles[0],
                unreal.SkeletalMeshComponent,
                mesh_asset_name
            )

            if skeletal_comp and skeletal_comp_handle:
                # add imported skeletal mesh asset to skeletal mesh component
                skeletal_comp.set_skeletal_mesh_asset(unreal.load_asset(mesh_asset_path))

                groom_comp, groom_comp_handle = Unreal.create_blueprint_component(
                    blueprint_asset,
                    skeletal_comp_handle,
                    unreal.GroomComponent,
                    groom_asset_name
                )

                # add binding asset and groom asset to groom component
                groom_comp.set_groom_asset(unreal.load_asset(groom_asset_path))
                groom_comp.set_binding_asset(unreal.load_asset(binding_asset_path))
        return blueprint_asset_path

    @staticmethod
    def add_groom_component_to_blueprint(groom_asset_path, mesh_asset_path, binding_asset_path):
        """
        Adds a groom component to a blueprint asset with specific skeletal mesh. If queried blueprint asset does not
        exist, creates a blueprint asset with a skeletal mesh component that has a child groom component populated by a
        groom asset and binding asset.

        :param dict groom_asset_path: The unreal asset path to the imported groom asset.
        :param str mesh_asset_path: The unreal asset path to the associated mesh asset.
        :param str binding_asset_path: The unreal asset path to the created binding asset.
        :return str blueprint_asset_path: The unreal path to the blueprint asset.
        """
        asset_registry = unreal.AssetRegistryHelpers.get_asset_registry()
        registry_options = unreal.AssetRegistryDependencyOptions()
        registry_options.set_editor_property('include_hard_package_references', True)

        groom_asset_name = groom_asset_path.split('/')[-1]

        references = list(asset_registry.get_referencers(mesh_asset_path, registry_options) or [])
        subsystem = unreal.get_engine_subsystem(unreal.SubobjectDataSubsystem)
        bp_subobject_library = unreal.SubobjectDataBlueprintFunctionLibrary

        if references:
            for reference_path in references:
                if unreal.EditorAssetLibrary.find_asset_data(reference_path).asset_class_path.asset_name == 'Blueprint':

                    blueprint_asset = Unreal.get_asset(reference_path)
                    subobject_data_handles = subsystem.k2_gather_subobject_data_for_blueprint(blueprint_asset)

                    skeletal_mesh_component_handle = None
                    groom_component = None

                    groom_asset = Unreal.get_asset(groom_asset_path)
                    mesh_asset = Unreal.get_asset(mesh_asset_path)
                    binding_asset = Unreal.get_asset(binding_asset_path)

                    for data_handle in subobject_data_handles:
                        subobject = bp_subobject_library.get_object(bp_subobject_library.get_data(data_handle))
                        if type(subobject) == unreal.SkeletalMeshComponent:
                            if subobject.get_skeletal_mesh_asset() == mesh_asset:
                                skeletal_mesh_component_handle = data_handle
                        if type(subobject) == unreal.GroomComponent:
                            if subobject.get_editor_property('groom_asset') == groom_asset:
                                groom_component = subobject

                    if not groom_component:
                        groom_component, groom_component_handle = Unreal.create_blueprint_component(
                            blueprint_asset,
                            skeletal_mesh_component_handle,
                            unreal.GroomComponent,
                            groom_asset_name
                        )

                        # add binding asset and groom asset to groom component
                        groom_component.set_groom_asset(groom_asset)
                        groom_component.set_binding_asset(binding_asset)
                        unreal.EditorAssetLibrary.save_loaded_asset(blueprint_asset)

                    return str(reference_path)
        # if there is no references to the surface mesh asset, create new blueprint
        else:
            blueprint_asset_path = Unreal.create_blueprint_for_groom(
                groom_asset_path,
                mesh_asset_path,
                binding_asset_path
            )
            unreal.EditorAssetLibrary.save_loaded_asset(unreal.load_asset(blueprint_asset_path))
            return blueprint_asset_path

    @staticmethod
    def get_assets_on_actor(actor, only_type=None):
        """
        Gets only actors that are created by directly instancing assets.
        """
        assets = []

        # only get the asset type specified in only_type if it is provided
        if not only_type or only_type == 'StaticMesh':
            for component in actor.get_components_by_class(unreal.StaticMeshComponent):
                if component.static_mesh and actor.get_class().get_name() == 'StaticMeshActor':
                    # make sure we only get one unique instance of the asset
                    if component.static_mesh not in assets:
                        assets.append(component.static_mesh)

        for component in actor.get_components_by_class(unreal.SkeletalMeshComponent):
            if component.skeletal_mesh:
                # only get the asset type specified in only_type if it is provided
                if not only_type or only_type == 'SkeletalMesh':
                    # make sure we only get one unique instance of the asset
                    if component.skeletal_mesh not in assets:
                        assets.append(component.skeletal_mesh)

                # only get the asset type specified in only_type if it is provided
                if not only_type or only_type == 'AnimSequence':
                    if component.animation_mode == unreal.AnimationMode.ANIMATION_SINGLE_NODE:
                        if component.animation_data and component.animation_data.anim_to_play not in assets:
                            assets.append(component.animation_data.anim_to_play)

        return assets

    @staticmethod
    def get_asset_actors_in_level():
        """
        Gets actors from the active level that have assets assigned to them.
        """
        actors = []
        actor_subsystem = unreal.get_editor_subsystem(unreal.EditorActorSubsystem)

        for actor in actor_subsystem.get_all_level_actors():
            if Unreal.get_assets_on_actor(actor):
                actors.append(actor)
        return actors

    @staticmethod
    def get_asset_actor_by_label(label):
        """
        Gets the asset actor by the given label.
        """
        for actor in Unreal.get_asset_actors_in_level():
            if label == actor.get_actor_label():
                return actor

    @staticmethod
    def has_asset_actor_with_label(label):
        """
        Checks if the level has actors with the given label.
        """
        for actor in Unreal.get_asset_actors_in_level():
            if label == actor.get_actor_label():
                return True
        return False

    @staticmethod
    def delete_all_asset_actors():
        """
        Deletes all actors from the active level that have assets assigned to them.
        """
        actor_subsystem = unreal.get_editor_subsystem(unreal.EditorActorSubsystem)
        for actor in Unreal.get_asset_actors_in_level():
            actor_subsystem.destroy_actor(actor)
            break

    @staticmethod
    def delete_asset_actor_with_label(label):
        """
        Deletes the actor with the given label.
        """
        actor_subsystem = unreal.get_editor_subsystem(unreal.EditorActorSubsystem)
        for actor in Unreal.get_asset_actors_in_level():
            if label == actor.get_actor_label():
                actor_subsystem.destroy_actor(actor)
                break


class UnrealImportAsset(Unreal):
    # Unreal's FBX importer ignores point moves up to THRESH_POINTS_ARE_SAME
    # and then drops a morph that has no moved points left.
    IMPORTER_STILL_CM = 2e-5

    @classmethod
    def still_morphs(cls, names, maxima):
        """Existing morphs that the source still has but that move no vertex here.

        Unreal cannot store them, so their names disappear on reimport without
        changing the shape. A name absent from the source, or a source in which
        nothing moves any more, is a real loss and stops the import.
        """
        missing = sorted(name for name in names
                         if name not in maxima or not math.isfinite(maxima[name]))
        if missing:
            raise RuntimeError('Source export would remove existing morphs: ' + ', '.join(missing))
        still = {name for name in names if maxima[name] <= cls.IMPORTER_STILL_CM}
        if still and len(still) == len(names):
            raise RuntimeError('Source export would remove existing morphs: ' + ', '.join(sorted(still)))
        return still

    @classmethod
    def preserved_morph_threshold(cls, names, maxima, requested):
        moving = set(names) - cls.still_morphs(names, maxima)
        if not moving:
            return float(requested)
        return min(float(requested), min(maxima[name] for name in moving) * .999)

    def __init__(self, file_path, asset_data, property_data):
        """
        Initializes the import with asset data and property data.

        :param str file_path: The full path to the file to import.
        :param dict asset_data: A dictionary that contains various data about the asset.
        :param PropertyData property_data: A property data instance that contains all property values of the tool.
        """
        self._file_path = file_path
        self._asset_data = asset_data
        self._property_data = property_data
        self._import_task = unreal.AssetImportTask()
        self._options = None

    def set_skeleton(self):
        """
        Sets a skeleton to the import options.
        """
        skeleton_path = self._asset_data.get('skeleton_asset_path')
        if skeleton_path:
            self._options.skeleton = self.get_asset(skeleton_path)

    def set_physics_asset(self):
        """
        Sets a physics asset to the import options.
        """
        asset_path = self._asset_data.get('asset_path')
        physics_asset_path = self._property_data.get('unreal_physics_asset_path', {}).get('value', '')
        automatic = self._property_data.get('auto_create_physics_asset', {}).get('value', True)
        default_physics_asset = f'{asset_path}_PhysicsAsset'
        self._options.create_physics_asset = False
        self._options.physics_asset = None
        # Explicit assignment is independent of implicit lookup/creation.
        if physics_asset_path:
            physics_asset = unreal.load_asset(physics_asset_path)
            if not physics_asset:
                raise ValueError(f'Explicit Physics Asset is missing: {physics_asset_path}')
        elif automatic:
            physics_asset = unreal.load_asset(default_physics_asset)
        else:
            physics_asset = None

        if physics_asset:
            self._options.create_physics_asset = False
            self._options.physics_asset = physics_asset
        elif automatic and not physics_asset_path:
            self._options.create_physics_asset = True

    def set_static_mesh_import_options(self):
        """
        Sets the static mesh import options.
        """
        if self._asset_data.get('_asset_type') == 'StaticMesh':
            self._options.mesh_type_to_import = unreal.FBXImportType.FBXIT_STATIC_MESH
            self._options.static_mesh_import_data.import_mesh_lo_ds = False

            import_data = unreal.FbxStaticMeshImportData()
            self.set_settings(
                self._property_data['unreal']['import_method']['fbx']['static_mesh_import_data'],
                import_data
            )
            self._options.static_mesh_import_data = import_data

    def set_skeletal_mesh_import_options(self):
        """
        Sets the skeletal mesh import options.
        """
        if self._asset_data.get('_asset_type') == 'SkeletalMesh':
            self.set_skeleton()
            self.set_physics_asset()
            self._options.mesh_type_to_import = unreal.FBXImportType.FBXIT_SKELETAL_MESH
            self._options.skeletal_mesh_import_data.import_mesh_lo_ds = False
            import_data = unreal.FbxSkeletalMeshImportData()
            skeletal_settings = self._property_data[
                'unreal'
            ]['import_method']['fbx']['skeletal_mesh_import_data']
            self.set_settings(
                skeletal_settings,
                import_data
            )
            hair_payload = self._asset_data.get('_hair_tool_payload')
            if hair_payload:
                # Vertex colors remain a useful non-Nanite fallback, but the
                # UV1/UV2/UV3 v3 payload is authoritative for Skeletal Nanite.
                import_data.set_editor_property(
                    'vertex_color_import_option',
                    unreal.VertexColorImportOption.REPLACE,
                )
                try:
                    import_data.set_editor_property('build_nanite', True)
                except Exception:
                    pass
            elif 'build_nanite' not in skeletal_settings:
                try:
                    import_data.set_editor_property('build_nanite', True)
                except Exception:
                    pass
            # Reimports must preserve facial deformation, even when a preset or
            # the hair payload requests Nanite. New assets are checked after import.
            existing = unreal.load_asset(self._asset_data.get('asset_path', ''))
            self._hair_nanite_before = None
            if (hair_payload and existing
                    and existing.get_class().get_name() == 'SkeletalMesh'):
                self._hair_nanite_before = existing.get_editor_property('nanite_settings').copy()
                try:
                    import_data.set_editor_property(
                        'build_nanite', self._hair_nanite_before.get_editor_property('enabled'))
                except Exception:
                    pass  # Restored and verified after legacy FBX import below.
            if (existing and existing.get_class().get_name() == 'SkeletalMesh'
                    and existing.get_editor_property('morph_targets')):
                self._morph_names_before = {m.get_name() for m in existing.get_editor_property('morph_targets')}
                maxima = (hair_payload or {}).get('evaluated_morph_max_delta_cm')
                if maxima is not None:
                    # Preserve weak authored morphs near the preset noise cutoff.
                    # The names come from the existing asset, not a character list.
                    requested = float(import_data.get_editor_property('morph_threshold_position'))
                    threshold = self.preserved_morph_threshold(self._morph_names_before, maxima, requested)
                    still = self.still_morphs(self._morph_names_before, maxima)
                    if still:
                        self._morph_names_before -= still
                        unreal.log_warning(str(len(still)) + ' existing morphs no longer move this mesh and will be '
                                           'removed: ' + ', '.join(sorted(still)))
                    threshold = self.set_retained_morph_threshold(existing, threshold)
                    if threshold < requested:
                        import_data.set_editor_property('morph_threshold_position', threshold)
                        unreal.log('Morph removal threshold lowered from ' + str(requested) + ' to ' + str(threshold))
                try:
                    import_data.set_editor_property('build_nanite', False)
                except Exception:
                    # Some UE 5.8 legacy FBX bindings omit this property. The
                    # mandatory post-import guard still enforces the policy.
                    pass
            self._options.skeletal_mesh_import_data = import_data

    @staticmethod
    def set_retained_morph_threshold(mesh, threshold):
        """Legacy reimport reads retained asset/LOD settings instead of task options."""
        retained = mesh.get_editor_property('asset_import_data')
        subsystem = unreal.get_editor_subsystem(unreal.SkeletalMeshEditorSubsystem)
        lod = subsystem.get_lod_build_settings(mesh, 0)
        threshold = min(float(threshold),
                        float(retained.get_editor_property('morph_threshold_position')),
                        float(lod.get_editor_property('morph_threshold_position')))
        if retained.get_editor_property('morph_threshold_position') > threshold:
            retained.set_editor_property('morph_threshold_position', threshold)
        if lod.get_editor_property('morph_threshold_position') > threshold:
            lod.set_editor_property('morph_threshold_position', threshold)
            subsystem.set_lod_build_settings(mesh, 0, lod)
        if (retained.get_editor_property('morph_threshold_position') > threshold + 1e-9
                or subsystem.get_lod_build_settings(mesh, 0).get_editor_property(
                    'morph_threshold_position') > threshold + 1e-9):
            raise RuntimeError('Legacy reimport did not retain the morph removal threshold')
        return threshold

    @staticmethod
    def _plugin_json(value):
        """Decode JSON returned by a reflected Codex audit library call."""
        candidates = value if isinstance(value, tuple) else (value,)
        for candidate in candidates:
            if isinstance(candidate, str) and candidate.lstrip().startswith('{'):
                return json.loads(candidate)
        raise RuntimeError(f'Unreal audit returned no JSON object: {value!r}')

    @staticmethod
    def _imported_skeletal_meshes(imported_object_paths):
        meshes = []
        for imported_path in imported_object_paths:
            imported_asset = unreal.load_asset(imported_path)
            if (
                imported_asset
                and imported_asset.get_class().get_name() == 'SkeletalMesh'
            ):
                meshes.append((imported_path, imported_asset))
        return meshes

    def ensure_hair_tool_nanite(self, imported_object_paths):
        """Preserve existing hair settings; new rigid hair may enable Nanite."""
        for asset_path, mesh in self._imported_skeletal_meshes(imported_object_paths):
            # UE 5.8 skeletal Nanite skips the morph deformation demonstrated by
            # the blink regression. Inspect real imported data, not mesh names.
            has_morphs = bool(mesh.get_editor_property('morph_targets'))
            if not has_morphs and not self._asset_data.get('_hair_tool_payload'):
                continue
            enabled = not has_morphs
            prior = getattr(self, '_hair_nanite_before', None)
            if str(asset_path).split('.', 1)[0] != str(self._asset_data.get('asset_path', '')).split('.', 1)[0]:
                prior = None
            try:
                settings = mesh.get_editor_property('nanite_settings')
                if prior is not None:
                    enabled = not has_morphs and bool(prior.get_editor_property('enabled'))
                    restored = prior.copy()
                    restored.set_editor_property('enabled', enabled)
                    if settings.export_text() == restored.export_text():
                        continue
                    settings = restored
                elif bool(settings.get_editor_property('enabled')) == enabled:
                    continue
                settings.set_editor_property('enabled', enabled)
                mesh.set_editor_property('nanite_settings', settings)
                for method_name in (
                    'notify_nanite_settings_changed',
                    'post_edit_change',
                ):
                    method = getattr(mesh, method_name, None)
                    if not callable(method):
                        continue
                    try:
                        method()
                    except Exception:
                        pass
                    break
                if has_morphs or prior is not None:
                    if not unreal.EditorAssetLibrary.save_loaded_asset(mesh):
                        raise RuntimeError('Could not persist preserved Nanite settings')
                    unreal.log(f'Skeletal Nanite settings preserved (morph guard={has_morphs}): "{asset_path}".')
                else:
                    unreal.log(f'Hair Tool Skeletal Nanite enabled after import: "{asset_path}".')
            except Exception as error:
                if has_morphs or prior is not None:
                    raise RuntimeError(f'Morph-safe import failed / Nanite preservation failed for "{asset_path}": {error}') from error
                unreal.log_warning(
                    f'Hair Tool Skeletal Nanite could not be enabled for '
                    f'"{asset_path}": {error}. Import remains successful.'
                )

    def ensure_hair_tool_uv_precision(self, imported_object_paths):
        """Keep the packed Random+Depth UV payload lossless after mesh build."""
        contract = self._asset_data.get('_hair_tool_payload') or {}
        if not contract.get('requires_full_precision_uvs'):
            return
        try:
            subsystem = unreal.get_editor_subsystem(
                unreal.SkeletalMeshEditorSubsystem
            )
        except Exception as error:
            unreal.log_warning(
                f'Hair Tool full-precision UV setup is unavailable: {error}. '
                'Packed Random/Depth data may lose precision.'
            )
            return

        for asset_path, mesh in self._imported_skeletal_meshes(imported_object_paths):
            try:
                settings = subsystem.get_lod_build_settings(mesh, 0)
                if bool(settings.get_editor_property('use_full_precision_u_vs')):
                    continue
                settings.set_editor_property('use_full_precision_u_vs', True)
                subsystem.set_lod_build_settings(mesh, 0, settings)
                unreal.log(
                    f'Hair Tool full-precision UVs enabled for "{asset_path}".'
                )
            except Exception as error:
                unreal.log_warning(
                    f'Hair Tool full-precision UVs could not be enabled for '
                    f'"{asset_path}": {error}. Packed Random/Depth data may '
                    'lose precision.'
                )

    def audit_hair_tool_payload(self, imported_object_paths):
        """Audit Skeletal-Nanite RFAOS UVs without interrupting automation."""
        contract = self._asset_data.get('_hair_tool_payload')
        if not contract:
            return

        stream_library = getattr(unreal, 'CodexMaterialToolsLibrary', None)
        stats_library = getattr(unreal, 'CodexGraphDumpToolsLibrary', None)
        if not stream_library or not stats_library:
            unreal.log_warning(
                'Hair Tool RFAOS UV payload could not be verified because the '
                'Codex mesh-audit libraries are not installed in this Unreal project.'
            )
            return

        asset_paths = [
            asset_path
            for asset_path, _mesh in self._imported_skeletal_meshes(
                imported_object_paths
            )
        ]
        if not asset_paths and self._asset_data.get('asset_path'):
            asset_paths.append(self._asset_data['asset_path'])
        if not asset_paths:
            unreal.log_warning(
                'Hair Tool import returned no Skeletal Mesh asset path; '
                'RFAOS payload verification was skipped.'
            )
            return

        payload_version = int(contract.get('version', 0))
        system_color_uv_index = int(contract.get('system_color_uv_index', 1))
        uv_rg_index = int(contract['uv_rg_index'])
        uv_ba_index = int(contract['uv_ba_index'])
        required_indices = [uv_rg_index, uv_ba_index]
        if payload_version >= 3:
            required_indices.append(system_color_uv_index)
        required_uv_count = max(required_indices) + 1
        tag = float(contract['uv_tag'])
        ao_tag = float(contract.get('ao_uv_tag', tag))
        whole_ao_tag = contract.get('whole_mesh_ao_uv_tag')
        expects_whole_ao = whole_ao_tag is not None and ao_tag == float(whole_ao_tag)
        minimum_range = 1.0 / 255.0

        for asset_path in asset_paths:
            try:
                stream_data = self._plugin_json(
                    stream_library.audit_skeletal_mesh_lod0_streams(asset_path)
                )
                channel_data = self._plugin_json(
                    stats_library.dump_skeletal_mesh_lod_vertex_color_stats(
                        asset_path,
                        0,
                    )
                )
            except Exception as error:
                unreal.log_warning(
                    f'Hair Tool RFAOS payload audit could not inspect '
                    f'"{asset_path}": {error}. Import remains successful.'
                )
                continue
            issues = []
            whole_ao_issues = []
            whole_ao_sections = []
            uv_count = int(stream_data.get('uv_channel_count', 0))
            if uv_count < required_uv_count:
                issues.append(
                    f'expected at least {required_uv_count} UV channels '
                    f'(UV0 plus HTUE payload UV{system_color_uv_index}/'
                    f'UV{uv_rg_index}/UV{uv_ba_index}), got {uv_count}'
                )

            sections = channel_data.get('sections') or []
            if not sections:
                issues.append('LOD0 has no section UV statistics')
            for section in sections:
                section_index = section.get('section_index', '?')
                uvs = {
                    int(item['uv_index']): item
                    for item in section.get('uvs', [])
                }
                rg = uvs.get(uv_rg_index)
                ba = uvs.get(uv_ba_index)
                system_rg = uvs.get(system_color_uv_index)
                if not rg or not ba or (payload_version >= 3 and not system_rg):
                    issues.append(
                        f'section {section_index} is missing HTUE payload '
                        f'UV{system_color_uv_index}/UV{uv_rg_index}/UV{uv_ba_index}'
                    )
                    continue

                for label, channel, expected_tag in (
                    ('Random/Depth', rg['u'], tag),
                    ('AO', ba['u'], ao_tag),
                ):
                    minimum = float(channel['min'])
                    maximum = float(channel['max'])
                    if minimum < expected_tag - 0.01 or maximum > expected_tag + 1.01:
                        issues.append(
                            f'section {section_index} {label} tag range is '
                            f'{minimum:.6f}..{maximum:.6f}, expected '
                            f'{expected_tag:.2f}..{expected_tag + 1.0:.2f}'
                        )

                if expects_whole_ao:
                    if not (
                        ao_tag - 0.01 <= float(ba['u']['min'])
                        <= float(ba['u']['max']) <= ao_tag + 1.01
                    ):
                        whole_ao_issues.append(f'section {section_index} missing AO tag {ao_tag:g}')
                    blue = section.get('b') or {}
                    alpha = section.get('a') or {}
                    if (
                        not blue.get('count')
                        or not alpha.get('count')
                        or float(alpha['min']) < 0.999
                        or not 0.0 <= float(blue['min']) <= float(blue['max']) <= 1.0
                    ):
                        whole_ao_issues.append(
                            f'section {section_index} missing valid source-triangle vertex B/A'
                        )
                    else:
                        whole_ao_sections.append(
                            f'{section_index}: {float(blue["min"]):.6f}..{float(blue["max"]):.6f}'
                        )

                factor_range = float(rg['v']['max']) - float(rg['v']['min'])
                ao_range = float(ba['u']['max']) - float(ba['u']['min'])
                if factor_range <= minimum_range:
                    issues.append(
                        f'section {section_index} Factor is constant '
                        f'(range {factor_range:.6f})'
                    )
                if ao_range <= minimum_range:
                    issues.append(
                        f'section {section_index} AO is constant '
                        f'(range {ao_range:.6f})'
                    )
                if payload_version >= 3:
                    for label, channel, minimum_valid in (
                        ('SystemColor.R', system_rg['u'], -0.01),
                        ('SystemColor.G', system_rg['v'], -0.01),
                        ('SystemColor.B', ba['v'], -1.01),
                    ):
                        minimum = float(channel['min'])
                        maximum = float(channel['max'])
                        if minimum < minimum_valid or maximum > 1.01:
                            issues.append(
                                f'section {section_index} {label} range is '
                                f'{minimum:.6f}..{maximum:.6f}, outside the '
                                'linear color and absence encoding range'
                            )

            if expects_whole_ao:
                if whole_ao_issues or not sections or len(whole_ao_sections) != len(sections):
                    issues.append('whole-mesh AO vertex B was not verified')
                    issues.extend(whole_ao_issues)
                else:
                    unreal.log(
                        f'Hair Tool whole-mesh AO verified for "{asset_path}": '
                        f'UV{uv_ba_index}.R tag {ao_tag:g}; vertex B by section '
                        + ', '.join(whole_ao_sections)
                    )

            if issues:
                unreal.log_warning(
                    f'Hair Tool RFAOS payload audit found an issue for '
                    f'"{asset_path}": ' + '; '.join(issues)
                    + '. Import remains successful; re-export the source hair '
                    'to refresh all grouped Hair Tool meshes.'
                )
            else:
                unreal.log(
                    f'Hair Tool RGB payload verified for "{asset_path}": '
                    f'UV{system_color_uv_index}=SystemColor.RG, '
                    f'UV{uv_rg_index}=packed Random+Depth/Factor, '
                    f'UV{uv_ba_index}=AO/SystemColor.B; material contract '
                    f'"{contract.get("material_master", "unspecified")}".'
                )

    def set_animation_import_options(self):
        """
        Sets the animation import options.
        """
        if self._asset_data.get('_asset_type') == 'AnimSequence':
            self.set_skeleton()
            self.set_physics_asset()
            self._options.mesh_type_to_import = unreal.FBXImportType.FBXIT_ANIMATION
            import_data = unreal.FbxAnimSequenceImportData()
            self.set_settings(
                self._property_data['unreal']['import_method']['fbx']['anim_sequence_import_data'],
                import_data,
            )
            self._options.anim_sequence_import_data = import_data

    def set_texture_import_options(self):
        """
        Sets the texture import options.
        """
        if self._property_data.get('import_materials_and_textures', {}).get('value', False):
            import_data = unreal.FbxTextureImportData()
            self.set_settings(
                self._property_data['unreal']['import_method']['fbx']['texture_import_data'],
                import_data
            )
            self._options.texture_import_data = import_data

    def set_groom_import_options(self):
        """
        Sets the groom import options.
        """
        self._options = unreal.GroomImportOptions()

        if self._asset_data.get('_asset_type') == 'Groom':
            import_data = unreal.GroomConversionSettings()
            self.set_settings(
                self._property_data['unreal']['import_method']['abc']['conversion_settings'],
                import_data
            )
            self._options.set_editor_property('conversion_settings', import_data)

    def set_fbx_import_task_options(self):
        """
        Sets the FBX import options.
        """
        self.set_import_task_options()

        import_materials_and_textures = self._property_data.get('import_materials_and_textures', {}).get('value', True)

        import_mesh = self._asset_data.get('_asset_type') in ['SkeletalMesh', 'StaticMesh']
        import_animations = self._asset_data.get('_asset_type') == 'AnimSequence'
        import_as_skeletal = self._asset_data.get('_asset_type') == 'SkeletalMesh'

        # set the options
        self._options = unreal.FbxImportUI()
        self._options.set_editor_property('automated_import_should_detect_type', False)
        self._options.set_editor_property('import_mesh', import_mesh)
        self._options.set_editor_property('import_as_skeletal', import_as_skeletal)
        self._options.set_editor_property('import_animations', import_animations)
        self._options.set_editor_property('import_materials', import_materials_and_textures)
        self._options.set_editor_property('import_textures', import_materials_and_textures)

        # set the static mesh import options
        self.set_static_mesh_import_options()

        # add the skeletal mesh import options
        self.set_skeletal_mesh_import_options()

        # add the animation import options
        self.set_animation_import_options()

        # add the texture import options
        self.set_texture_import_options()

    def set_abc_import_task_options(self):
        """
        Sets the ABC import options.
        """
        # set the options
        self.set_import_task_options()
        # set the groom import options
        self.set_groom_import_options()

    def set_usd_groom_import_task_options(self):
        """Configure Unreal 5.8's USD Stage importer for a Groom asset."""
        self.set_import_task_options()
        options = unreal.UsdStageImportOptions()
        options.set_editor_property('import_actors', False)
        options.set_editor_property('import_geometry', True)
        options.set_editor_property('import_skeletal_animations', False)
        options.set_editor_property('import_level_sequences', False)
        options.set_editor_property('import_materials', False)
        options.set_editor_property('import_groom_assets', True)
        options.set_editor_property('prim_path_folder_structure', False)

        group_count = max(int(self._asset_data.get('_ue_groom_group_count', 1)), 1)
        preset = self._asset_data.get('_ue_groom_deformation_preset')
        interpolation_groups = []
        for _group_index in range(group_count):
            group = unreal.HairGroupsInterpolation()
            interpolation = group.get_editor_property('interpolation_settings')
            if preset == 'UE_RIGGED_GUIDES':
                interpolation.set_editor_property('guide_type', unreal.GroomGuideType.RIGGED)
                interpolation.set_editor_property(
                    'rigged_guide_num_curves',
                    int(self._asset_data.get('_ue_groom_rigged_guide_num_curves', 64)),
                )
                interpolation.set_editor_property(
                    'rigged_guide_num_points',
                    int(self._asset_data.get('_ue_groom_rigged_guide_num_points', 8)),
                )
            else:
                interpolation.set_editor_property('guide_type', unreal.GroomGuideType.GENERATED)
                interpolation.set_editor_property('hair_to_guide_density', 0.1)

            # Low/Root avoids the expensive shape-matching build while keeping
            # root proximity stable for the initial Blender-to-UE handoff.
            interpolation.set_editor_property(
                'interpolation_quality',
                unreal.HairInterpolationQuality.LOW,
            )
            interpolation.set_editor_property(
                'interpolation_distance',
                unreal.HairInterpolationWeight.ROOT,
            )
            interpolation.set_editor_property('randomize_guide', False)
            interpolation.set_editor_property('use_unique_guide', False)
            group.set_editor_property('interpolation_settings', interpolation)
            interpolation_groups.append(group)

        options.set_editor_property('groom_interpolation_settings', interpolation_groups)
        self._options = options

    def set_import_task_options(self):
        """
        Sets common import options.
        """
        self._import_task.set_editor_property('filename', self._file_path)
        self._import_task.set_editor_property('destination_path', self._asset_data.get('asset_folder'))
        self._import_task.set_editor_property('replace_existing', True)
        self._import_task.set_editor_property('replace_existing_settings', True)
        self._import_task.set_editor_property(
            'automated',
            not self._property_data.get('advanced_ui_import', {}).get('value', False)
        )

    def _begin_managed_hair_import(self):
        """Admit only a generator-owned single-mesh import, before AssetTools runs.

        Its publisher already builds, saves and refreshes the exact Cloth target.
        The automatic G reimport watcher must not rebuild historical referencers.
        Missing native support is an explicit error, never an unsafe fallback.
        """
        marker = self._asset_data.get('_hair_guide_cloth')
        if (not isinstance(marker, dict) or set(marker) != {'package', 'role'}
                or marker.get('role') not in {'sim', 'render'}
                or self._asset_data.get('_asset_type') != 'SkeletalMesh'):
            raise RuntimeError('Invalid generator-owned Hair Guide Cloth import marker')
        content = marker['package']
        if (not isinstance(content, str) or len(content) != 64
                or any(c not in '0123456789abcdefABCDEF' for c in content)):
            raise RuntimeError('Hair Guide Cloth import marker needs its exact SHA256 package ID')
        if self._asset_data.get('lods'):
            raise RuntimeError('Managed Hair Guide Cloth import supports one FBX/LOD0 only; separate LOD RPCs require explicit owner propagation')
        path = self._asset_data.get('asset_path')
        if (not isinstance(path, str) or not path.startswith('/Game/') or ':' in path
                or '..' in path.split('/') or path != path.split('.', 1)[0]):
            raise RuntimeError('Managed Hair Guide Cloth import requires its exact mesh package path')
        library = getattr(unreal, 'CodexClothToolsLibrary', None)
        methods = ('begin_managed_hair_mesh_import', 'end_managed_hair_mesh_import', 'read_managed_hair_mesh_imports')
        if library is None or any(not callable(getattr(library, name, None)) for name in methods):
            raise RuntimeError('Native managed Hair Guide Cloth import guard is not loaded; import was not started')
        # Explicitly synchronous. get_objects() below additionally awaits native
        # async results before End, including error cleanup after a partial task.
        self._import_task.async_ = False
        request = str(uuid.uuid4())
        scope = {'request_id': request, 'mesh_asset_path': path, 'content_id': content,
                 'role': marker['role'], 'library': library}
        result = self._plugin_json(library.begin_managed_hair_mesh_import(path, request, content, marker['role']))
        self._managed_hair_import_receipts = [{'stage': 'begin', 'native': result}]
        unreal.log('SEND2UE_MANAGED_HAIR_IMPORT:' + json.dumps(self._managed_hair_import_receipts[-1], sort_keys=True))
        if (result.get('success') is not True or result.get('guard_version') != 1
                or result.get('state') != 'active' or result.get('request_id') != request
                or result.get('mesh_asset_path') != path or result.get('content_id') != content
                or result.get('role') != marker['role']):
            raise RuntimeError('Native managed hair import admission failed: ' + json.dumps(result, sort_keys=True))
        return scope

    def _end_managed_hair_import(self, scope, import_succeeded):
        """Retain the exact owner through import completion and exact mesh compile."""
        # AssetImportTask.get_objects() waits AsyncResults->WaitUntilDone(). Native
        # import/reimport delegates run before that result is marked complete.
        # This finally path also waits a partial/failed synchronous import task.
        completion_error = None
        try:
            self._import_task.get_objects()
            if not self._import_task.is_async_import_complete():
                raise RuntimeError('Native import results are not complete')
        except Exception as error:
            completion_error = error
            import_succeeded = False
        if completion_error is not None:
            # Completion is not proven: do not release native suppression. Its
            # owner/target stays visible through read_managed_hair_mesh_imports.
            failure = {'stage': 'completion_unproven', 'request_id': scope['request_id'],
                       'mesh_asset_path': scope['mesh_asset_path'], 'recovery_required': True,
                       'error': str(completion_error)}
            self._managed_hair_import_receipts.append(failure)
            unreal.log('SEND2UE_MANAGED_HAIR_IMPORT:' + json.dumps(failure, sort_keys=True))
            raise RuntimeError('Managed hair import completion is unproven; native scope retained: ' + json.dumps(failure, sort_keys=True)) from completion_error
        result = self._plugin_json(scope['library'].end_managed_hair_mesh_import(
            scope['mesh_asset_path'], scope['request_id'], bool(import_succeeded)))
        receipt = {'stage': 'end', 'native': result}
        self._managed_hair_import_receipts.append(receipt)
        unreal.log('SEND2UE_MANAGED_HAIR_IMPORT:' + json.dumps(receipt, sort_keys=True))
        if (result.get('success') is not True or result.get('guard_version') != 1
                or result.get('state') != 'ended' or result.get('request_id') != scope['request_id']
                or result.get('mesh_asset_path') != scope['mesh_asset_path']
                or result.get('mesh_ready') is not True
                or result.get('import_succeeded') is not bool(import_succeeded)):
            raise RuntimeError('Managed hair import scope could not end safely; inspect native ownership: ' + json.dumps(result, sort_keys=True))

    def run_import(self):
        # assign the options object to the import task and import the asset
        self._import_task.options = self._options
        scope = None
        import_succeeded = False
        import_error = None
        try:
            if '_hair_guide_cloth' in self._asset_data:
                scope = self._begin_managed_hair_import()
            unreal.AssetToolsHelpers.get_asset_tools().import_asset_tasks([self._import_task])

            imported_object_paths = list(self._import_task.get_editor_property('imported_object_paths'))
            if scope is not None:
                packages = {str(path).split('.', 1)[0] for path in imported_object_paths}
                if scope['mesh_asset_path'] not in packages:
                    raise RuntimeError('Managed hair import did not produce its exact mesh: ' + repr(imported_object_paths))
            if (
                (self._asset_data.get('_nested_pivot_component')
                 or self._asset_data.get('_linked_opening_assembly'))
                and self._asset_data.get('_asset_type') == 'StaticMesh'
            ):
                # A task can fail without raising and leave an older asset in place.
                # Assembly creation requires this import's exact mesh result,
                # before any material/post-import code can operate on that old asset.
                expected_path = str(self._asset_data.get('asset_path') or '').split('.', 1)[0]
                imported_packages = {str(path).split('.', 1)[0] for path in imported_object_paths}
                if not expected_path or expected_path not in imported_packages:
                    raise RuntimeError(
                        'Assembly import did not produce the expected StaticMesh: '
                        + expected_path + '; imported=' + repr(imported_object_paths)
                    )
                if not isinstance(unreal.load_asset(expected_path), unreal.StaticMesh):
                    raise RuntimeError(
                        'Assembly import result is missing or is not a StaticMesh: '
                        + expected_path
                    )
            expected_morphs = getattr(self, '_morph_names_before', set())
            if expected_morphs:
                for path, mesh in self._imported_skeletal_meshes(imported_object_paths):
                    actual = {m.get_name() for m in mesh.get_editor_property('morph_targets')}
                    missing = sorted(expected_morphs - actual)
                    if missing:
                        raise RuntimeError('Imported mesh lost existing morphs: ' + ', '.join(missing))
            self.ensure_hair_tool_uv_precision(imported_object_paths)
            self.ensure_hair_tool_nanite(imported_object_paths)
            self.audit_hair_tool_payload(imported_object_paths)
            import_succeeded = True
            return imported_object_paths
        except BaseException as error:
            import_error = error
            raise
        finally:
            if scope is not None:
                try:
                    self._end_managed_hair_import(scope, import_succeeded)
                except Exception as end_error:
                    if import_error is not None:
                        raise RuntimeError('Managed hair import failed: ' + str(import_error)
                            + '; owner cleanup also requires recovery: ' + str(end_error)) from end_error
                    raise


class UnrealImportSequence(Unreal):
    def __init__(self, asset_path, file_path, track_name, start=None, end=None):
        """
        Initializes the import with asset data and property data.

        :param str asset_path: The project path to the asset.
        :param str file_path: The full file path to the import file.
        :param str track_name: The name of the track.
        :param int start: The start frame.
        :param int end: The end frame.
        """
        self._asset_path = asset_path
        self._file_path = file_path
        self._track_name = track_name
        self._control_channel_mappings = []
        self._sequence = self.get_asset(asset_path)
        self._control_rig_settings = unreal.MovieSceneUserImportFBXControlRigSettings()

        if start and end:
            self._control_rig_settings.start_time_range = int(start)
            self._control_rig_settings.end_time_range = int(end)

    @staticmethod
    def get_control_rig_mappings():
        """
        Set the control rig mappings.

        :return list[tuple]: A list channels, transforms and negations that define the control rig mappings.
        """
        return [
            (unreal.FControlRigChannelEnum.BOOL, unreal.FTransformChannelEnum.TRANSLATE_X, False),
            (unreal.FControlRigChannelEnum.FLOAT, unreal.FTransformChannelEnum.TRANSLATE_Y, False),
            (unreal.FControlRigChannelEnum.VECTOR2DX, unreal.FTransformChannelEnum.TRANSLATE_X, False),
            (unreal.FControlRigChannelEnum.VECTOR2DY, unreal.FTransformChannelEnum.TRANSLATE_Y, False),
            (unreal.FControlRigChannelEnum.POSITION_X, unreal.FTransformChannelEnum.TRANSLATE_X, False),
            (unreal.FControlRigChannelEnum.POSITION_Y, unreal.FTransformChannelEnum.TRANSLATE_Y, False),
            (unreal.FControlRigChannelEnum.POSITION_Z, unreal.FTransformChannelEnum.TRANSLATE_Z, False),
            (unreal.FControlRigChannelEnum.ROTATOR_X, unreal.FTransformChannelEnum.ROTATE_X, False),
            (unreal.FControlRigChannelEnum.ROTATOR_Y, unreal.FTransformChannelEnum.ROTATE_Y, False),
            (unreal.FControlRigChannelEnum.ROTATOR_Z, unreal.FTransformChannelEnum.ROTATE_Z, False),
            (unreal.FControlRigChannelEnum.SCALE_X, unreal.FTransformChannelEnum.SCALE_X, False),
            (unreal.FControlRigChannelEnum.SCALE_Y, unreal.FTransformChannelEnum.SCALE_Y, False),
            (unreal.FControlRigChannelEnum.SCALE_Z, unreal.FTransformChannelEnum.SCALE_Z, False)

        ]

    def set_control_mapping(self, control_channel, fbx_channel, negate):
        """
        Sets the control mapping.

        :param str control_channel: The unreal enum of the control channel.
        :param str fbx_channel: The unreal enum of the transform channel.
        :param bool negate: Whether or not the mapping is negated.
        :return str: A list of python commands that will be run by unreal engine.
        """
        control_map = unreal.ControlToTransformMappings()
        control_map.set_editor_property('control_channel', control_channel)
        control_map.set_editor_property('fbx_channel', fbx_channel)
        control_map.set_editor_property('negate', negate)
        self._control_maps.append(control_map)

    def remove_level_sequence_keyframes(self):
        """
        Removes all key frames from the given sequence and track name.
        """
        bindings = {binding.get_name(): binding for binding in self._sequence.get_bindings()}
        binding = bindings.get(self._track_name)
        track = binding.get_tracks()[0]
        section = track.get_sections()[0]
        for channel in section.get_channels():
            for key in channel.get_keys():
                channel.remove_key(key)

    def run_import(self, import_type='control_rig'):
        """
        Imports key frames onto the given sequence track name from a file.

        :param str import_type: What type of sequence import to run.
        """
        sequencer_tools = unreal.SequencerTools()
        self.remove_level_sequence_keyframes()

        if import_type == 'control_rig':
            for control_channel, fbx_channel, negate in self.get_control_rig_mappings():
                self.set_control_mapping(control_channel, fbx_channel, negate)

            self._control_rig_settings.control_channel_mappings = self._control_channel_mappings
            self._control_rig_settings.insert_animation = False
            self._control_rig_settings.import_onto_selected_controls = False
            sequencer_tools.import_fbx_to_control_rig(
                world=unreal.EditorLevelLibrary.get_editor_world(),
                sequence=self._sequence,
                actor_with_control_rig_track=self._track_name,
                selected_control_rig_names=[],
                import_fbx_control_rig_settings=self._control_rig_settings,
                import_filename=self._file_path
            )


class UnrealRemoteCalls:
    @staticmethod
    def get_lod_count(asset_path):
        """
        Gets the number of lods on the given asset.

        :param str asset_path: The path to the unreal asset.
        :return int: The number of lods on the asset.
        """
        lod_count = 0
        asset = Unreal.get_asset(asset_path)
        if asset.__class__.__name__ == 'SkeletalMesh':
            lod_count = unreal.get_editor_subsystem(unreal.SkeletalMeshEditorSubsystem).get_lod_count(asset)

        if asset.__class__.__name__ == 'StaticMesh':
            lod_count = unreal.get_editor_subsystem(unreal.StaticMeshEditorSubsystem).get_lod_count(asset)

        return lod_count
    @staticmethod
    def get_asset_type(asset_path):
        """
        Gets the asset type of the given asset.

        :param str asset_path: The path to the unreal asset.
        :return str: The number of lods on the asset.
        """
        asset = Unreal.get_asset(asset_path)
        if asset:
            return asset.__class__.__name__

    @staticmethod
    def asset_exists(asset_path):
        """
        Checks to see if an asset exist in unreal.

        :param str asset_path: The path to the unreal asset.
        :return bool: Whether the asset exists.
        """
        return bool(unreal.load_asset(asset_path))

    @staticmethod
    def directory_exists(asset_path):
        """
        Checks to see if a directory exist in unreal.

        :param str asset_path: The path to the unreal asset.
        :return bool: Whether or not the asset exists.
        """
        # TODO fix this when the unreal API is fixed where it queries the registry correctly
        #  https://jira.it.epicgames.com/browse/UE-142234
        # return unreal.EditorAssetLibrary.does_directory_exist(asset_path)
        return True

    @staticmethod
    def get_static_mesh_collision_info(asset_path):
        """
        Gets the number of convex and simple collisions on a static mesh.

        :param str asset_path: The path to the unreal asset.
        :return str: The name of the complex collision.
        """
        mesh = Unreal.get_asset(asset_path)
        return {
            'simple': unreal.get_editor_subsystem(unreal.StaticMeshEditorSubsystem).get_simple_collision_count(mesh),
            'convex': unreal.get_editor_subsystem(unreal.StaticMeshEditorSubsystem).get_convex_collision_count(mesh),
            'customized': mesh.get_editor_property('customized_collision')
        }

    @staticmethod
    def get_material_index_by_name(asset_path, material_name):
        """
        Checks to see if an asset has a complex collision.

        :param str asset_path: The path to the unreal asset.
        :param str material_name: The name of the material.
        :return str: The name of the complex collision.
        """
        mesh = Unreal.get_asset(asset_path)
        if mesh.__class__.__name__ == 'SkeletalMesh':
            for index, material in enumerate(mesh.materials):
                if material.material_slot_name == material_name:
                    return index
        if mesh.__class__.__name__ == 'StaticMesh':
            for index, material in enumerate(mesh.static_materials):
                if material.material_slot_name == material_name:
                    return index

    @staticmethod
    def get_enabled_plugins():
        """
        Checks to see if the current project has certain plugins enabled.

        :returns: Returns a list of missing plugins if any.
        :rtype: list[str]
        """
        # Query Unreal's live plugin manager first. Reading only the .uproject
        # misses engine plugins that are enabled by default or pulled in as a
        # dependency (notably HairStrands and USDImporter in UE 5.8).
        plugin_library = getattr(unreal, 'PluginBlueprintLibrary', None)
        if plugin_library:
            return list(plugin_library.get_enabled_plugin_names())

        # Compatibility fallback for older engine versions without the
        # Blueprint plugin utility library.
        uproject_path = unreal.Paths.get_project_file_path()
        with open(uproject_path, 'r') as uproject:
            project_data = json.load(uproject)

        return [
            plugin.get('Name')
            for plugin in project_data.get('Plugins', [])
            if plugin.get('Enabled')
        ]

    @staticmethod
    def get_project_settings_value(config_name, section_name, setting_name):
        """
        Gets a specified setting value from a project settings file. Note: method only works correctly
        with config sections with unique setting names.

        :param str config_name: The config file to use in the unreal project config directory.
        :param str section_name: The section to query in the config file.
        :param str setting_name: The setting to query in the supplied section.
        :return: Value of the queried setting.
        """
        uproject_path = unreal.Paths.get_project_file_path() 
        config_path = os.path.join(os.path.dirname(uproject_path), 'Config',  f'{config_name}.ini') # type: ignore
        if not os.path.exists(config_path):
            return None

        from configparser import ConfigParser
        # setting strict to False to bypass duplicate keys in the config file
        parser = ConfigParser(strict=False)
        parser.read(config_path)

        return parser.get(section_name, setting_name, fallback=None)
    
    @staticmethod
    def is_using_legacy_fbx_importer():
        if float(unreal.SystemLibrary.get_engine_version().split('-')[0].rsplit('.',1)[0]) >= 5.5:
            value = unreal.SystemLibrary.get_console_variable_string_value(r'Interchange.FeatureFlags.Import.FBX')
            return value.lower() in ['false', '0']
        else:
            return True

    @staticmethod
    def has_socket(asset_path, socket_name):
        """
        Checks to see if an asset has a socket.

        :param str asset_path: The path to the unreal asset.
        :param str socket_name: The name of the socket to look for.
        :return bool: Whether the asset has the given socket or not.
        """
        mesh = Unreal.get_asset(asset_path)
        return bool(mesh.find_socket(socket_name))

    @staticmethod
    def has_binding_groom_asset(binding_asset_path, groom_asset_path):
        """
        Checks to see if the binding asset at binding_asset_path has the groom asset set at groom_asset_path.

        :param str binding_asset_path: The path to the unreal binding asset.
        :param str groom_asset_path: The path to the unreal groom asset.
        :return bool: Whether the binding asset has the given groom.
        """
        binding_asset = unreal.load_asset(binding_asset_path)
        groom_asset = unreal.load_asset(groom_asset_path)

        if binding_asset and groom_asset:
            return bool(binding_asset.get_editor_property('groom') == groom_asset)
        return False

    @staticmethod
    def has_binding_target(binding_asset_path, target_mesh_path):
        """
        Checks to see if the binding asset at binding_asset_path has the target skeletal mesh asset
        set at target_mesh_path.

        :param str binding_asset_path: The path to the unreal binding asset.
        :param str target_mesh_path: The path to the unreal skeletal mesh asset.
        :return bool: Whether the binding asset has the given skeletal mesh target.
        """
        binding_asset = unreal.load_asset(binding_asset_path)
        mesh_asset = unreal.load_asset(target_mesh_path)

        if binding_asset and mesh_asset:
            return bool(binding_asset.get_editor_property('target_skeletal_mesh') == mesh_asset)
        return False

    @staticmethod
    def has_groom_and_mesh_components(blueprint_asset_path, binding_asset_path, groom_asset_path, mesh_asset_path):
        """
        Checks if a blueprint asset has mesh and groom components with the correct assets.

        :param str blueprint_asset_path: The path to the unreal blueprint asset.
        :param str binding_asset_path: The path to the unreal binding asset.
        :param str groom_asset_path: The path to the unreal groom asset.
        :param str mesh_asset_path: The path to the unreal mesh asset.
        :return bool: Whether the blueprint asset has the right mesh and groom components configured.
        """
        component_handles = Unreal.get_component_handles(blueprint_asset_path)

        groom_handle = Unreal.get_groom_handle(component_handles, binding_asset_path, groom_asset_path)
        mesh_handle = Unreal.get_skeletal_mesh_handle(component_handles, mesh_asset_path)

        return groom_handle and mesh_handle and Unreal.is_parent_component_of_child(mesh_handle, groom_handle)

    @staticmethod
    def has_groom_component(blueprint_asset_path, binding_asset_path, groom_asset_path):
        """
        Checks if a blueprint asset has groom component with the correct assets.

        :param str blueprint_asset_path: The path to the unreal blueprint asset.
        :param str binding_asset_path: The path to the unreal binding asset.
        :param str groom_asset_path: The path to the unreal groom asset.
        :return bool: Whether the blueprint asset has the right groom component configured.
        """
        component_handles = Unreal.get_component_handles(blueprint_asset_path)
        groom_handle = Unreal.get_groom_handle(component_handles, binding_asset_path, groom_asset_path)

        if groom_handle:
            return True
        return False

    @staticmethod
    def has_mesh_component(blueprint_asset_path, mesh_asset_path):
        """
        Checks if a blueprint asset has mesh component with the correct assets.

        :param str blueprint_asset_path: The path to the unreal blueprint asset.
        :param str mesh_asset_path: The path to the unreal mesh asset.
        :return bool: Whether the blueprint asset has the right mesh and groom components configured.
        """
        component_handles = Unreal.get_component_handles(blueprint_asset_path)
        mesh_handle = Unreal.get_skeletal_mesh_handle(component_handles, mesh_asset_path)

        if mesh_handle:
            return True
        return False

    @staticmethod
    def has_socket_outer(asset_path, socket_name):
        """
        Checks to see if an asset has a socket and the owner (outer) is assigned to the mesh.

        :param str asset_path: The path to the unreal asset.
        :param str socket_name: The name of the socket to look for.
        :return bool: Whether the asset has the given socket and the owner (outer) is properly assigned or not.
        """
        mesh = Unreal.get_asset(asset_path)
        socket = mesh.find_socket(socket_name)
        if socket:
            return socket.get_outer() == mesh
        else:
            return False

    @staticmethod
    def delete_asset(asset_path):
        """
        Deletes an asset in unreal.

        :param str asset_path: The path to the unreal asset.
        :return bool: Whether the asset was deleted.
        """
        if unreal.EditorAssetLibrary.does_asset_exist(asset_path):
            unreal.EditorAssetLibrary.delete_asset(asset_path)

    @staticmethod
    def delete_directory(directory_path):
        """
        Deletes a folder and its contents in unreal.

        :param str directory_path: The game path to the unreal project folder.
        :return bool: Whether the directory was deleted.
        """
        if unreal.EditorAssetLibrary.does_directory_exist(directory_path):
            unreal.EditorAssetLibrary.delete_directory(directory_path)

    @staticmethod
    def import_asset(file_path, asset_data, property_data):
        """
        Imports an asset to unreal based on the asset data in the provided dictionary.

        :param str file_path: The full path to the file to import.
        :param dict asset_data: A dictionary of import parameters.
        :param dict property_data: A dictionary representation of the properties.
        """
        # import if valid file_path was provided
        if file_path:
            unreal_import_asset = UnrealImportAsset(
                file_path=file_path,
                asset_data=asset_data,
                property_data=property_data
            )
            file_path, file_type = os.path.splitext(file_path)
            if file_type.lower() == '.fbx':
                unreal_import_asset.set_fbx_import_task_options()
            elif file_type.lower() == '.abc':
                unreal_import_asset.set_abc_import_task_options()
            elif file_type.lower() in {'.usd', '.usda', '.usdc'} and asset_data.get('_ue_groom_adapter'):
                unreal_import_asset.set_usd_groom_import_task_options()

            # run the import task
            imported_object_paths = unreal_import_asset.run_import()
            if asset_data.get('_ue_groom_adapter'):
                result = {'imported_object_paths': imported_object_paths}
                for imported_object_path in imported_object_paths:
                    imported_asset = unreal.load_asset(imported_object_path)
                    if imported_asset and imported_asset.__class__.__name__ == 'GroomAsset':
                        result['groom_asset_path'] = imported_asset.get_outermost().get_name()
                        result['groom_material_path'] = Unreal.configure_groom_from_blender_preview(
                            imported_asset,
                            asset_data,
                        )
                        unreal.EditorAssetLibrary.save_loaded_asset(
                            imported_asset,
                            only_if_is_dirty=False,
                        )
                        break
                return result
            return imported_object_paths

    @staticmethod
    def create_asset(asset_path, asset_class=None, asset_factory=None, unique_name=True):
        """
        Creates a new unreal asset.

        :param str asset_path: The project path to the asset.
        :param str asset_class: The name of the unreal asset class.
        :param str asset_factory: The name of the unreal factory.
        :param bool unique_name: Whether the check if the name is unique before creating the asset.
        """
        asset_class = getattr(unreal, asset_class)
        factory = getattr(unreal, asset_factory)()

        unreal_asset = Unreal.create_asset(asset_path, asset_class, factory, unique_name)
        return unreal_asset

    @staticmethod
    def create_binding_asset(groom_asset_path, mesh_asset_path):
        """
        Creates a groom binding asset.

        :param str groom_asset_path: The unreal asset path to the imported groom asset.
        :param str mesh_asset_path: The unreal asset path to the associated mesh asset.
        :return str binding_asset_path: The unreal asset path to the created binding asset.
        """
        return Unreal.create_binding_asset(groom_asset_path, mesh_asset_path)

    @staticmethod
    def create_blueprint_with_groom(groom_asset_path, mesh_asset_path, binding_asset_path):
        """
        Adds a groom component to a blueprint asset with specific skeletal mesh. If queried blueprint asset does not
        exist, create a blueprint asset with a skeletal mesh component that has a child groom component with the
        imported groom asset and binding asset.

        :param dict groom_asset_path: The unreal asset path to the imported groom asset.
        :param str mesh_asset_path: The unreal asset path to the associated mesh asset.
        :param str binding_asset_path: The unreal asset path to the created binding asset.
        :return str blueprint_asset_path: The unreal path to the blueprint asset.
        """
        return Unreal.add_groom_component_to_blueprint(groom_asset_path, mesh_asset_path, binding_asset_path)

    @staticmethod
    def import_sequence_track(asset_path, file_path, track_name, start=None, end=None):
        """
        Initializes the import with asset data and property data.

        :param str asset_path: The project path to the asset.
        :param str file_path: The full file path to the import file.
        :param str track_name: The name of the track.
        :param int start: The start frame.
        :param int end: The end frame.
        """
        unreal_import_sequence = UnrealImportSequence(
            asset_path=asset_path,
            file_path=file_path,
            track_name=track_name,
            start=start,
            end=start
        )
        # run the import task
        unreal_import_sequence.run_import()

    @staticmethod
    def import_skeletal_mesh_lod(asset_path, file_path, index):
        """
        Imports a lod onto a skeletal mesh.

        :param str asset_path: The project path to the skeletal mesh in unreal.
        :param str file_path: The path to the file that contains the lods on disk.
        :param int index: Which lod index to import the lod on.
        """
        skeletal_mesh = Unreal.get_asset(asset_path)
        skeletal_mesh_subsystem = unreal.get_editor_subsystem(unreal.SkeletalMeshEditorSubsystem)
        result = skeletal_mesh_subsystem.import_lod(skeletal_mesh, index, file_path)
        if result == -1:
            raise RuntimeError(f"{file_path} import failed!")

    @staticmethod
    def import_static_mesh_lod(asset_path, file_path, index):
        """
        Imports a lod onto a static mesh.

        :param str asset_path: The project path to the skeletal mesh in unreal.
        :param str file_path: The path to the file that contains the lods on disk.
        :param int index: Which lod index to import the lod on.
        """
        static_mesh = Unreal.get_asset(asset_path)
        static_mesh_subsystem = unreal.get_editor_subsystem(unreal.StaticMeshEditorSubsystem)
        result = static_mesh_subsystem.import_lod(static_mesh, index, file_path)
        if result == -1:
            raise RuntimeError(f"{file_path} import failed!")

    @staticmethod
    def set_skeletal_mesh_lod_build_settings(asset_path, index, property_data):
        """
        Sets the lod build settings for skeletal mesh.

        :param str asset_path: The project path to the skeletal mesh in unreal.
        :param int index: Which lod index to import the lod on.
        :param dict property_data: A dictionary representation of the properties.
        """
        skeletal_mesh = Unreal.get_asset(asset_path)
        skeletal_mesh_subsystem = unreal.get_editor_subsystem(unreal.SkeletalMeshEditorSubsystem)
        options = unreal.SkeletalMeshBuildSettings()
        options = Unreal.set_settings(
            property_data['unreal']['editor_skeletal_mesh_library']['lod_build_settings'],
            options
        )
        skeletal_mesh_subsystem.set_lod_build_settings(skeletal_mesh, index, options)

    @staticmethod
    def set_static_mesh_lod_build_settings(asset_path, index, property_data):
        """
        Sets the lod build settings for static mesh.

        :param str asset_path: The project path to the static mesh in unreal.
        :param int index: Which lod index to import the lod on.
        :param dict property_data: A dictionary representation of the properties.
        """
        static_mesh = Unreal.get_asset(asset_path)
        static_mesh_subsystem = unreal.get_editor_subsystem(unreal.StaticMeshEditorSubsystem)
        options = unreal.MeshBuildSettings()
        options = Unreal.set_settings(
            property_data['unreal']['editor_static_mesh_library']['lod_build_settings'],
            options
        )
        static_mesh_subsystem.set_lod_build_settings(static_mesh, index, options)

    @staticmethod
    def reset_skeletal_mesh_lods(asset_path, property_data):
        """
        Removes all lods on the given skeletal mesh.

        :param str asset_path: The project path to the skeletal mesh in unreal.
        :param dict property_data: A dictionary representation of the properties.
        """
        skeletal_mesh = Unreal.get_asset(asset_path)
        skeletal_mesh_subsystem = unreal.get_editor_subsystem(unreal.SkeletalMeshEditorSubsystem)
        lod_count = skeletal_mesh_subsystem.get_lod_count(skeletal_mesh)
        if lod_count > 1:
            skeletal_mesh.remove_lo_ds(list(range(1, lod_count)))

        lod_settings_path = property_data.get('unreal_skeletal_mesh_lod_settings_path', {}).get('value', '')
        if lod_settings_path:
            data_asset = Unreal.get_asset(asset_path)
            skeletal_mesh.lod_settings = data_asset
            skeletal_mesh_subsystem.regenerate_lod(skeletal_mesh, new_lod_count=lod_count)

    @staticmethod
    def reset_static_mesh_lods(asset_path):
        """
        Removes all lods on the given static mesh.

        :param str asset_path: The project path to the static mesh in unreal.
        """
        static_mesh = Unreal.get_asset(asset_path)
        static_mesh_subsystem = unreal.get_editor_subsystem(unreal.StaticMeshEditorSubsystem)
        lod_count = static_mesh_subsystem.get_lod_count(static_mesh)
        if lod_count > 1:
            static_mesh_subsystem.remove_lods(static_mesh)

    @staticmethod
    def set_static_mesh_sockets(asset_path, asset_data):
        """
        Sets sockets on a static mesh.

        :param str asset_path: The project path to the skeletal mesh in unreal.
        :param dict asset_data: A dictionary of import parameters.
        """
        static_mesh = Unreal.get_asset(asset_path)
        for socket_name, socket_data in asset_data.get('sockets').items():
            socket = unreal.StaticMeshSocket(static_mesh)

            # apply the socket settings
            socket.set_editor_property('relative_location', socket_data.get('relative_location'))
            socket.set_editor_property('relative_rotation', socket_data.get('relative_rotation'))
            socket.set_editor_property('relative_scale', socket_data.get('relative_scale'))
            socket.set_editor_property('socket_name', socket_name)

            # if that socket already exists remove it
            existing_socket = static_mesh.find_socket(socket_name)
            if existing_socket:
                static_mesh.remove_socket(existing_socket)

            # create a new socket
            static_mesh.add_socket(socket)

    @staticmethod
    def get_lod_build_settings(asset_path, index):
        """
        Gets the lod build settings from the given asset.

        :param str asset_path: The project path to the asset.
        :param int index: The lod index to check.
        :return dict: A dictionary of lod build settings.
        """
        build_settings = None
        mesh = Unreal.get_asset(asset_path)
        if not mesh:
            raise RuntimeError(f'"{asset_path}" was not found in the unreal project!')
        if mesh.__class__.__name__ == 'SkeletalMesh':
            skeletal_mesh_subsystem = unreal.get_editor_subsystem(unreal.SkeletalMeshEditorSubsystem)
            build_settings = skeletal_mesh_subsystem.get_lod_build_settings(mesh, index)
        if mesh.__class__.__name__ == 'StaticMesh':
            static_mesh_subsystem = unreal.get_editor_subsystem(unreal.StaticMeshEditorSubsystem)
            build_settings = static_mesh_subsystem.get_lod_build_settings(mesh, index)

        return Unreal.object_attributes_to_dict(build_settings)

    @staticmethod
    def get_bone_path_to_root(asset_path, bone_name):
        """
        Gets the path to the root bone from the given skeleton.

        :param str asset_path: The project path to the asset.
        :param str bone_name: The name of the bone to start from.
        :return list: A list of bone name all the way to the root bone.
        """
        animation = Unreal.get_asset(asset_path)
        path = unreal.AnimationLibrary.find_bone_path_to_root(animation, bone_name)
        return [str(i) for i in path]

    @staticmethod
    def get_bone_transform_for_frame(asset_path, bone_name, frame):
        """
        Gets the transformations of the given bone on the given frame.

        :param str asset_path: The project path to the asset.
        :param str bone_name: The name of the bone to get the transforms of.
        :param float frame: The frame number.
        :return dict: A dictionary of transformation values.
        """
        animation = Unreal.get_asset(asset_path)
        path = unreal.AnimationLibrary.find_bone_path_to_root(animation, bone_name)
        transform = Unreal.get_bone_pose_for_frame(animation, bone_name, frame, True)
        world_rotation = unreal.Rotator()
        world_location = unreal.Transform()

        # this walks the bone hierarchy to get the world transforms
        for bone in path:
            bone_transform = Unreal.get_bone_pose_for_frame(animation, str(bone), frame, True)
            world_rotation = world_rotation.combine(bone_transform.rotation.rotator())
            world_location = world_location.multiply(bone_transform)

        return {
            'scale': transform.scale3d.to_tuple(),
            'world_rotation': world_rotation.transform().rotation.euler().to_tuple(),
            'local_rotation': transform.rotation.euler().to_tuple(),
            'world_location': world_location.translation.to_tuple(),
            'local_location': transform.translation.to_tuple()
        }

    @staticmethod
    def get_bone_count(skeleton_path):
        """
        Gets the bone count from the given skeleton.

        :param str skeleton_path: The project path to the skeleton.
        :return int: The number of bones.
        """
        skeleton = unreal.load_asset(skeleton_path)
        return len(skeleton.get_editor_property('bone_tree'))

    @staticmethod
    def get_origin(asset_path):
        """
        Gets the location of the asset origin.

        :param str asset_path: The project path to the asset.
        :return list: A list of bone name all the way to the root bone.
        """
        mesh = Unreal.get_asset(asset_path)
        return mesh.get_bounds().origin.to_tuple()

    @staticmethod
    def get_morph_target_names(asset_path):
        """
        Gets the name of the morph targets on the given asset.

        :param str asset_path: The project path to the asset.
        :return list[str]: A list of morph target names.
        """
        skeletal_mesh = Unreal.get_asset(asset_path)
        return list(skeletal_mesh.get_all_morph_target_names())

    @staticmethod
    def get_sequence_track_keyframe(asset_path, track_name, curve_name, frame):
        """
        Gets the transformations of the given bone on the given frame.

        :param str asset_path: The project path to the asset.
        :param str track_name: The name of the track.
        :param str curve_name: The curve name.
        :param float frame: The frame number.
        :return dict: A dictionary of transformation values.
        """
        sequence = unreal.load_asset(asset_path)
        bindings = {binding.get_name(): binding for binding in sequence.get_bindings()}
        binding = bindings.get(track_name)
        track = binding.get_tracks()[0]
        section = track.get_sections()[0]
        data = {}
        for channel in section.get_channels():
            if channel.get_name().startswith(curve_name):
                for key in channel.get_keys():
                    if key.get_time().frame_number.value == frame:
                        data[channel.get_name()] = key.get_value()
        return data

    @staticmethod
    def import_animation_fcurves(asset_path, fcurve_file_path):
        """
        Imports fcurves from a file onto an animation sequence.

        :param str asset_path: The project path to the skeletal mesh in unreal.
        :param str fcurve_file_path: The file path to the fcurve file.
        """
        animation_sequence = Unreal.get_asset(asset_path)
        with open(fcurve_file_path, 'r') as fcurve_file:
            fcurve_data = json.load(fcurve_file)

        for fcurve_name, keys in fcurve_data.items():
            unreal.AnimationLibrary.add_curve(animation_sequence, fcurve_name)
            for key in keys:
                unreal.AnimationLibrary.add_float_curve_key(animation_sequence, fcurve_name, key[0], key[1])

    @staticmethod
    def does_curve_exist(asset_path, curve_name):
        """
        Checks if the fcurve exists on the animation sequence.

        :param str asset_path: The project path to the skeletal mesh in unreal.
        :param str curve_name: The fcurve name.
        """
        animation_sequence = Unreal.get_asset(asset_path)
        return unreal.AnimationLibrary.does_curve_exist(
            animation_sequence,
            curve_name,
            unreal.RawCurveTrackTypes.RCT_FLOAT
        )

    @staticmethod
    def instance_asset(asset_path, location, rotation, scale, label):
        """
        Instances the given asset into the active level.

        :param str asset_path: The project path to the asset in unreal.
        :param list location: The unreal actor world location.
        :param list rotation: The unreal actor world rotation.
        :param list scale: The unreal actor world scale.
        :param str label: The unreal actor label.
        """
        asset = Unreal.get_asset(asset_path)
        actor_subsystem = unreal.get_editor_subsystem(unreal.EditorActorSubsystem)

        # if the unique name is found delete it
        if Unreal.has_asset_actor_with_label(label):
            Unreal.delete_asset_actor_with_label(label)

        # spawn the actor
        actor = actor_subsystem.spawn_actor_from_object(
            asset,
            location,
            rotation=rotation,
            transient=False
        )
        actor.set_actor_label(label)

        # set the transforms of the actor with the tag that matches the unique name
        actor = Unreal.get_asset_actor_by_label(label)
        if actor:
            actor.set_actor_transform(
                new_transform=unreal.Transform(
                    location=location,
                    rotation=rotation,
                    scale=scale
                ),
                sweep=False,
                teleport=True
            )

    @staticmethod
    def delete_all_asset_actors():
        """
        Deletes all asset actors from the current level.
        """
        Unreal.delete_all_asset_actors()

    @staticmethod
    def get_asset_actor_transforms(label):
        """
        Get the transforms for the provided actor.

        :param str label: The unreal actor label.
        :returns: A dictionary of transforms.
        :rtype: dict
        """
        actor = Unreal.get_asset_actor_by_label(label)
        if actor:
            root_component = actor.get_editor_property('root_component')
            return {
                'location': root_component.get_world_location().to_tuple(),
                'rotation': root_component.get_world_rotation().to_tuple(),
                'scale': root_component.get_world_scale().to_tuple(),
            }
