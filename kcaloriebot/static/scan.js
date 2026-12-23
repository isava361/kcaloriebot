"use strict";
/* Barcodes: the live camera, a photo of the code, or its digits by hand. */
const BARCODE_FORMATS = ["ean_13", "ean_8", "upc_a"];
let scanToken = 0, scanStream = null, decoder = null;
/* The last digit of an EAN or UPC code checks the others: it weeds out misreads. */
function validBarcode(code) {
  if (!/^(\d{8}|\d{12}|\d{13}|\d{14})$/.test(code)) return false;
  const digits = [...code].map(Number);
  const check = digits.pop();
  const sum = digits.reverse().reduce((total, digit, index) => total + digit * (index % 2 ? 1 : 3), 0);
  return (10 - sum % 10) % 10 === check;
}
function loadScript(source) {
  return new Promise((resolve, reject) => {
    const script = document.createElement("script");
    script.src = source;
    script.onload = resolve;
    script.onerror = () => { script.remove(); reject(new Error("Не удалось загрузить распознавание штрихкодов.")); };
    document.head.append(script);
  });
}
/* iOS WebViews have no BarcodeDetector, so they get a bundled decoder, loaded
   only when it is needed. Both read a canvas and return the digits or "". */
async function makeDecoder() {
  try {
    if ("BarcodeDetector" in window && (await BarcodeDetector.getSupportedFormats()).includes("ean_13")) {
      const detector = new BarcodeDetector({formats: BARCODE_FORMATS});
      return async (canvas) => (await detector.detect(canvas)).map(code => code.rawValue).find(validBarcode) || "";
    }
  } catch { /* present but unusable: fall through to the bundled decoder */ }
  if (!window.ZXing) await loadScript("/static/barcode-zxing.js");
  const {BarcodeFormat, DecodeHintType, MultiFormatReader, HTMLCanvasElementLuminanceSource, BinaryBitmap, HybridBinarizer} = window.ZXing;
  const reader = new MultiFormatReader();
  reader.setHints(new Map([
    [DecodeHintType.POSSIBLE_FORMATS, [BarcodeFormat.EAN_13, BarcodeFormat.EAN_8, BarcodeFormat.UPC_A]],
    [DecodeHintType.TRY_HARDER, true]]));
  return async (canvas) => {
    try {
      const code = reader.decodeWithState(new BinaryBitmap(new HybridBinarizer(new HTMLCanvasElementLuminanceSource(canvas)))).getText();
      return validBarcode(code) ? code : "";
    } catch { return ""; } // «not found» is an exception there
  };
}
const barcodeDecoder = () => decoder ||= makeDecoder().catch(error => { decoder = null; throw error; });
function stopCamera() {
  scanToken++;
  scanStream?.getTracks().forEach(track => track.stop());
  scanStream = null;
  $("scan-video").srcObject = null;
  $("scan-camera").hidden = true;
}
function scanStatus(text) { $("scan-status").textContent = text; }
async function startCamera() {
  stopCamera();
  const token = scanToken;
  const current = () => token === scanToken && $("scan-dialog").open;
  if (!navigator.mediaDevices?.getUserMedia) { scanStatus("Камера здесь недоступна. Сфотографируйте штрихкод или введите цифры."); return; }
  scanStatus("Включаем камеру…");
  let stream;
  try {
    stream = await navigator.mediaDevices.getUserMedia({audio: false, video: {facingMode: "environment", width: {ideal: 1280}, height: {ideal: 720}}});
  } catch (error) {
    if (current()) scanStatus(error.name === "NotAllowedError"
      ? "Доступ к камере закрыт. Сфотографируйте штрихкод или введите цифры." : "Камеру включить не удалось. Сфотографируйте штрихкод или введите цифры.");
    return;
  }
  // The sheet may have been closed while the permission was being asked.
  if (!current()) { stream.getTracks().forEach(track => track.stop()); return; }
  scanStream = stream;
  const video = $("scan-video");
  video.srcObject = stream;
  $("scan-camera").hidden = false;
  try {
    await video.play();
    const decode = await barcodeDecoder();
    if (!current()) return;
    scanStatus("Наведите камеру на штрихкод.");
    const canvas = document.createElement("canvas");
    const context = canvas.getContext("2d", {willReadFrequently: true});
    while (current()) {
      if (video.videoWidth) {
        const scale = Math.min(1, 960 / video.videoWidth);
        canvas.width = Math.round(video.videoWidth * scale);
        canvas.height = Math.round(video.videoHeight * scale);
        context.drawImage(video, 0, 0, canvas.width, canvas.height);
        const code = await decode(canvas);
        if (!current()) return;
        if (code) { stopCamera(); await findProduct(code); return; }
      }
      await new Promise(resolve => setTimeout(resolve, 150));
    }
  } catch (error) {
    if (!current()) return;
    stopCamera();
    scanStatus(`${error.message} Можно ввести цифры.`);
  }
}
/* A photo may lie on its side; small copies also forgive a blurred one. */
async function decodePhoto(file) {
  const decode = await barcodeDecoder();
  for (const size of [1600, 800]) {
    const upright = await drawPhoto(file, size);
    for (const turn of [0, 1]) {
      let canvas = upright;
      if (turn) {
        canvas = document.createElement("canvas");
        canvas.width = upright.height;
        canvas.height = upright.width;
        const context = canvas.getContext("2d");
        context.translate(canvas.width, 0);
        context.rotate(Math.PI / 2);
        context.drawImage(upright, 0, 0);
      }
      const code = await decode(canvas);
      if (code) return code;
    }
  }
  return "";
}
let productRequest = 0;
async function findProduct(code) {
  const request = ++productRequest;
  tg?.HapticFeedback?.impactOccurred?.("light");
  $("scan-form").elements.barcode.value = code;
  scanStatus(`Ищем товар ${code}…`);
  const from = $("scan-dialog").dataset.from;
  let item = null;
  try { item = await api(`products/${code}`); }
  catch (error) {
    if (request !== productRequest || !$("scan-dialog").open) return;
    if (error.status !== 404) { scanStatus(`${error.message} Нажмите «Найти товар», чтобы повторить.`); return; }
  }
  if (request !== productRequest || !$("scan-dialog").open) return;
  if (item) openFood(productTemplate(item), {template: true, from, hint: "Данные Open Food Facts вносят пользователи — сверьте их с упаковкой."});
  else openFood(null, {from, hint: `Товара со штрихкодом ${code} нет в базе. Перепишите название и значения с упаковки.`});
}
function openScan(from = "") {
  $("scan-form").reset();
  switchDialog("scan-dialog", from);
  startCamera();
}
$("scan-dialog").addEventListener("close", () => { productRequest++; stopCamera(); });
$("scan-photo").addEventListener("change", async event => {
  const file = event.target.files[0];
  event.target.value = "";
  if (!file) return;
  stopCamera();
  scanStatus("Ищем штрихкод на фото…");
  const token = scanToken;
  let code = "";
  try { code = await decodePhoto(file); }
  catch (error) { if (token === scanToken) scanStatus(error.message); return; }
  if (token !== scanToken || !$("scan-dialog").open) return;
  if (code) await findProduct(code);
  else scanStatus("Штрихкод на фото не нашёлся. Снимите его крупнее или введите цифры.");
});
submit("scan-form", async (form) => {
  const code = form.get("barcode").replace(/\s/g, "");
  if (!validBarcode(code)) throw new Error("Проверьте цифры: в штрихкоде их 8, 12, 13 или 14, и последняя не сходится с остальными.");
  stopCamera();
  await findProduct(code);
});
// A camera left running behind another app would keep its light on.
document.addEventListener("visibilitychange", () => {
  if (!$("scan-dialog").open) return;
  if (document.hidden) { if (scanStream) { stopCamera(); $("scan-dialog").dataset.paused = "true"; } }
  else if ($("scan-dialog").dataset.paused) { delete $("scan-dialog").dataset.paused; startCamera(); }
});
