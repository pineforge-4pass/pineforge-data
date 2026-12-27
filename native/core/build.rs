fn main() {
    // macOS links an extension module only when it is told that Python brings the missing names.
    pyo3_build_config::add_extension_module_link_args();
}
