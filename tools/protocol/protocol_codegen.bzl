"""Declarative Starlark rules for MCU Bridge protocol code generation and staging."""

load("@com_google_protobuf//bazel/common:proto_info.bzl", "ProtoInfo")

def _join(*parts):
    return "/".join([p.strip("/") for p in parts if p])

def _relativize(path, root):
    prefix = root.rstrip("/") + "/"
    return path[len(prefix):] if path.startswith(prefix) else path

def _nanopb_source_bundle_impl(ctx):
    out_prefix = ctx.attr.out_dir
    opt_symlinks = []
    for opt_file in ctx.files.options_files:
        opt_link = ctx.actions.declare_file(_join(out_prefix, "_options", opt_file.basename))
        ctx.actions.symlink(output = opt_link, target_file = opt_file)
        opt_symlinks.append(opt_link)

    outputs = []
    out_root = None

    for target in ctx.attr.protos:
        proto_info = target[ProtoInfo]
        target_outputs = []
        for src in proto_info.direct_sources:
            src_rel = _relativize(src.path, proto_info.proto_source_root)
            stem = src_rel[:-len(".proto")]
            for ext in (".pb.h", ".pb.c"):
                out_file = ctx.actions.declare_file(_join(out_prefix, stem + ext))
                if out_root == None:
                    out_root = out_file.path[:-len(stem + ext)]
                target_outputs.append(out_file)
                outputs.append(out_file)

        args = ctx.actions.args()
        for inc in proto_info.transitive_proto_path.to_list():
            args.add("-I{}".format(inc))
        args.add("--plugin=protoc-gen-custom={}".format(ctx.executable._nanopb_plugin.path))
        if opt_symlinks:
            args.add("--custom_opt=-I{}".format(opt_symlinks[0].dirname))
        args.add('--custom_opt=--library-include-format=#include "%s"')
        args.add("--custom_out={}".format(out_root.rstrip("/")))
        args.add_all(proto_info.direct_sources)

        ctx.actions.run(
            inputs = depset(
                direct = proto_info.direct_sources + opt_symlinks,
                transitive = [proto_info.transitive_sources, proto_info.transitive_descriptor_sets],
            ),
            outputs = target_outputs,
            tools = [
                ctx.attr._protoc[DefaultInfo].files_to_run,
                ctx.attr._nanopb_plugin[DefaultInfo].files_to_run,
            ],
            executable = ctx.executable._protoc,
            arguments = [args],
            env = {
                "NANOPB_PB2_NO_REBUILD": "1",
                "NANOPB_PB2_TEMP_DIR": ctx.genfiles_dir.path,
            },
            mnemonic = "BridgeNanopbProto",
            progress_message = "Generating Nanopb C/H sources for {}".format(target.label.name),
        )

    for target in ctx.attr.rpc_protos:
        proto_info = target[ProtoInfo]
        target_outputs = []
        for src in proto_info.direct_sources:
            src_rel = _relativize(src.path, proto_info.proto_source_root)
            stem = src_rel[:-len(".proto")]
            out_file = ctx.actions.declare_file(_join(out_prefix, stem + ".rpc.pb.h"))
            if out_root == None:
                out_root = out_file.path[:-len(stem + ".rpc.pb.h")]
            target_outputs.append(out_file)
            outputs.append(out_file)

        args = ctx.actions.args()
        for inc in proto_info.transitive_proto_path.to_list():
            args.add("-I{}".format(inc))
        args.add("--plugin=protoc-gen-custom={}".format(ctx.executable._pw_rpc_plugin.path))
        args.add("--custom_opt=--no-legacy-namespace")
        args.add("--custom_out={}".format(out_root.rstrip("/")))
        args.add_all(proto_info.direct_sources)

        ctx.actions.run(
            inputs = depset(
                direct = proto_info.direct_sources,
                transitive = [proto_info.transitive_sources, proto_info.transitive_descriptor_sets],
            ),
            outputs = target_outputs,
            tools = [
                ctx.attr._protoc[DefaultInfo].files_to_run,
                ctx.attr._pw_rpc_plugin[DefaultInfo].files_to_run,
            ],
            executable = ctx.executable._protoc,
            arguments = [args],
            mnemonic = "BridgePwRpcNanopbProto",
            progress_message = "Generating pw_rpc Nanopb headers for {}".format(target.label.name),
        )

    return [DefaultInfo(files = depset(outputs))]

protocol_nanopb_bundle = rule(
    implementation = _nanopb_source_bundle_impl,
    attrs = {
        "options_files": attr.label_list(allow_files = [".options"]),
        "out_dir": attr.string(default = "nanopb_bundle"),
        "protos": attr.label_list(providers = [ProtoInfo], mandatory = True),
        "rpc_protos": attr.label_list(providers = [ProtoInfo]),
        "_nanopb_plugin": attr.label(
            default = Label("@nanopb//:protoc-gen-nanopb"),
            executable = True,
            cfg = "exec",
        ),
        "_protoc": attr.label(
            default = Label("@com_google_protobuf//:protoc"),
            executable = True,
            cfg = "exec",
        ),
        "_pw_rpc_plugin": attr.label(
            default = Label("@pigweed//pw_rpc/py:plugin_nanopb"),
            executable = True,
            cfg = "exec",
        ),
    },
    doc = "Generates Nanopb and pw_rpc C/C++ bindings directly as buildable outputs.",
)

def _protocol_py_proto_impl(ctx):
    out_prefix = ctx.attr.out_dir
    pkg_prefix = ctx.label.package + "/" if ctx.label.package else ""
    proto_root = None
    outputs = []
    out_root = None

    for proto in ctx.files.srcs:
        rel_path = proto.short_path[len(pkg_prefix):] if proto.short_path.startswith(pkg_prefix) else proto.short_path
        if proto_root == None:
            proto_root = proto.path[:-len(rel_path)].rstrip("/")
        stem = rel_path[:-len(".proto")]
        for ext in ("_pb2.py", "_pb2.pyi"):
            out_file = ctx.actions.declare_file(_join(out_prefix, stem + ext))
            if out_root == None:
                out_root = out_file.path[:-len(stem + ext)]
            outputs.append(out_file)

    well_known_root = None
    for f in ctx.files.well_known_protos:
        if f.short_path.endswith("google/protobuf/descriptor.proto"):
            well_known_root = f.path[:-len("/google/protobuf/descriptor.proto")]
            break
    if well_known_root == None:
        fail("well_known_protos must include google/protobuf/descriptor.proto")

    args = ctx.actions.args()
    args.add("-I{}".format(proto_root))
    args.add("-I{}".format(well_known_root))
    args.add("--python_out={}".format(out_root.rstrip("/")))
    args.add("--plugin=protoc-gen-mypy={}".format(ctx.executable._mypy_plugin.path))
    args.add("--mypy_out={}".format(out_root.rstrip("/")))
    args.add_all(ctx.files.srcs)

    ctx.actions.run(
        inputs = ctx.files.srcs + ctx.files.well_known_protos,
        outputs = outputs,
        tools = [
            ctx.attr._protoc[DefaultInfo].files_to_run,
            ctx.attr._mypy_plugin[DefaultInfo].files_to_run,
        ],
        executable = ctx.executable._protoc,
        arguments = [args],
        mnemonic = "BridgePyProto",
        progress_message = "Generating protobuf==5.28.3 *_pb2.py and mypy-protobuf *_pb2.pyi",
    )
    return [DefaultInfo(files = depset(outputs))]

protocol_py_proto_bundle = rule(
    implementation = _protocol_py_proto_impl,
    attrs = {
        "out_dir": attr.string(default = "py_proto"),
        "srcs": attr.label_list(allow_files = [".proto"], mandatory = True),
        "well_known_protos": attr.label(
            default = Label("@protoc_28_3//:well_known_protos"),
            allow_files = True,
        ),
        "_mypy_plugin": attr.label(
            default = Label("//tools/protocol:protoc_gen_mypy"),
            executable = True,
            cfg = "exec",
        ),
        "_protoc": attr.label(
            default = Label("@protoc_28_3//:protoc"),
            allow_single_file = True,
            executable = True,
            cfg = "exec",
        ),
    },
    doc = "Generates Python _pb2.py and mypy-protobuf _pb2.pyi stubs with pinned protoc 28.3.",
)

def _declare_bundle_files(ctx, prefix, rel_paths):
    files = []
    for rel in rel_paths:
        files.append(ctx.actions.declare_file(_join(prefix, rel)))
    return files

def _protocol_render_bundle_impl(ctx):
    prefix = ctx.attr.out_dir
    cpp_files = _declare_bundle_files(ctx, _join(prefix, "cpp"), ["rpc_protocol.h", "rpc_hw_config.h"])
    uci_files = _declare_bundle_files(ctx, _join(prefix, "uci"), ["mcubridge", "config_schema.json"])
    script_files = _declare_bundle_files(ctx, _join(prefix, "scripts"), ["defaults.sh"])

    py_rel_files = [
        "protocol.py",
        "config_schema_pb2.py",
        "config_schema_pb2.pyi",
        "mcu_wire_pb2.py",
        "mcu_wire_pb2.pyi",
        "cloud_gateway_pb2.py",
        "cloud_gateway_pb2.pyi",
        "gateway/__init__.py",
        "gateway/gateway_control_pb2.py",
        "gateway/gateway_control_pb2.pyi",
    ]
    daemon_all = _declare_bundle_files(ctx, _join(prefix, "daemon/mcubridge/protocol"), py_rel_files)
    client_all = _declare_bundle_files(ctx, _join(prefix, "client/mcubridge_client"), py_rel_files)

    all_outputs = cpp_files + uci_files + script_files + daemon_all + client_all
    bundle_root = cpp_files[0].dirname[:-len("/cpp")]
    pb2_root = ctx.files.raw_py_proto[0].dirname
    for f in ctx.files.raw_py_proto:
        if f.basename == "config_schema_pb2.py":
            pb2_root = f.dirname
            break

    args = ctx.actions.args()
    args.add("--bundle-dir", bundle_root)
    args.add("--pb2-dir", pb2_root)
    args.add("--version-file", ctx.file.version_file.path)

    ctx.actions.run(
        inputs = ctx.files.raw_py_proto + ctx.files.templates + [ctx.file.version_file],
        outputs = all_outputs,
        tools = [ctx.attr._generator[DefaultInfo].files_to_run],
        executable = ctx.executable._generator,
        arguments = [args],
        mnemonic = "BridgeProtocolRender",
        progress_message = "Rendering protocol Jinja templates and sanitized Python bindings",
    )

    daemon_py = [f for f in daemon_all if f.extension == "py"]
    daemon_pyi = [f for f in daemon_all if f.extension == "pyi"]
    client_py = [f for f in client_all if f.extension == "py"]
    client_pyi = [f for f in client_all if f.extension == "pyi"]

    return [
        DefaultInfo(files = depset(all_outputs)),
        OutputGroupInfo(
            cpp = depset(cpp_files),
            uci = depset(uci_files),
            scripts = depset(script_files),
            daemon_py = depset(daemon_py),
            daemon_pyi = depset(daemon_pyi),
            client_py = depset(client_py),
            client_pyi = depset(client_pyi),
        ),
    ]

protocol_render_bundle = rule(
    implementation = _protocol_render_bundle_impl,
    attrs = {
        "out_dir": attr.string(default = "bundle"),
        "raw_py_proto": attr.label(mandatory = True),
        "templates": attr.label_list(allow_files = [".j2"], mandatory = True),
        "version_file": attr.label(allow_single_file = True, mandatory = True),
        "_generator": attr.label(
            default = Label("//tools/protocol:protocol_render_bin"),
            executable = True,
            cfg = "exec",
        ),
    },
    doc = "Renders Jinja protocol outputs and sanitized Python bindings inside Bazel.",
)

def _staged_py_sources_impl(ctx):
    pkg_prefix = ctx.label.package + "/" if ctx.label.package else ""
    marker = "/" + ctx.attr.package_root_marker + "/"
    outputs = []

    for f in ctx.files.static_srcs:
        rel = f.short_path[len(pkg_prefix):] if f.short_path.startswith(pkg_prefix) else f.short_path
        out = ctx.actions.declare_file(_join(ctx.attr.stage_dir, rel))
        ctx.actions.symlink(output = out, target_file = f)
        outputs.append(out)

    for f in ctx.files.generated_srcs:
        if marker in f.short_path:
            _, _, tail = f.short_path.partition(marker)
            rel = ctx.attr.package_root_marker + "/" + tail
        elif f.short_path.startswith(ctx.attr.package_root_marker + "/"):
            rel = f.short_path
        else:
            fail("Generated source {} missing marker {}".format(f.short_path, marker))
        out = ctx.actions.declare_file(_join(ctx.attr.stage_dir, rel))
        ctx.actions.symlink(output = out, target_file = f)
        outputs.append(out)

    return [DefaultInfo(files = depset(outputs))]

staged_py_sources = rule(
    implementation = _staged_py_sources_impl,
    attrs = {
        "generated_srcs": attr.label_list(allow_files = [".py"], mandatory = True),
        "package_root_marker": attr.string(mandatory = True),
        "stage_dir": attr.string(default = "_staged"),
        "static_srcs": attr.label_list(allow_files = [".py"], mandatory = True),
    },
    doc = "Stages checked-in Python sources alongside Bazel-generated protocol bindings cleanly.",
)
