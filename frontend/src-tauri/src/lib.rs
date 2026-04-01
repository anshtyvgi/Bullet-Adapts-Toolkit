use std::process::Command;

#[tauri::command]
fn spawn_backend() -> Result<String, String> {
    // Get the backend path relative to the app
    let backend_dir = std::env::current_dir()
        .map_err(|e| e.to_string())?
        .parent()
        .and_then(|p| Some(p.join("backend")))
        .unwrap_or_default();

    Command::new("python3")
        .args(["-m", "uvicorn", "main:app", "--host", "127.0.0.1", "--port", "8420"])
        .current_dir(&backend_dir)
        .spawn()
        .map_err(|e| format!("Failed to start backend: {}", e))?;

    Ok("Backend started".to_string())
}

#[cfg_attr(mobile, tauri::mobile_entry_point)]
pub fn run() {
    tauri::Builder::default()
        .plugin(tauri_plugin_dialog::init())
        .plugin(tauri_plugin_shell::init())
        .plugin(tauri_plugin_fs::init())
        .invoke_handler(tauri::generate_handler![spawn_backend])
        .setup(|_app| {
            // Auto-start python backend
            let _ = spawn_backend();
            Ok(())
        })
        .run(tauri::generate_context!())
        .expect("error while running tauri application");
}
