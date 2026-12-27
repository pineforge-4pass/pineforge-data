fn main() {
    pyo3_build_config::add_extension_module_link_args();
    if std::env::var("CARGO_CFG_TARGET_ENV").as_deref() == Ok("msvc")
        && std::env::var("DEBUG").as_deref() == Ok("false")
    {
        // Keep the link time and the build machine's PDB identity out of stripped wheels.
        println!("cargo:rustc-cdylib-link-arg=/Brepro");
        println!("cargo:rustc-cdylib-link-arg=/DEBUG:NONE");
    }
}
