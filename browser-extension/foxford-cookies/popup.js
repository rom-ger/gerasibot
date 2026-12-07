async function displayStatus() {
  const {syncStatus} = await chrome.storage.local.get("syncStatus");
  document.getElementById("status").textContent = syncStatus
    ? `${syncStatus.message} Последняя попытка: ${new Date(syncStatus.at).toLocaleTimeString("ru-RU")}.`
    : "Передача ещё не выполнялась.";
}

document.getElementById("sync").addEventListener("click", async event => {
  const button = event.currentTarget;
  button.disabled = true;
  try {
    await chrome.runtime.sendMessage({type: "sync"});
    await displayStatus();
  } finally {
    button.disabled = false;
  }
});
void displayStatus();
