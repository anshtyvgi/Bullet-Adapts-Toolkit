const { contextBridge, ipcRenderer } = require("electron");

contextBridge.exposeInMainWorld("electronAPI", {
  selectFolder: () => ipcRenderer.invoke("select-folder"),
  selectFiles: (options) => ipcRenderer.invoke("select-files", options),
  selectFile: (options) => ipcRenderer.invoke("select-file", options),
});
