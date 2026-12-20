// 選挙ポスター貼りの報告ページ（/poster/{合言葉}）。ログイン不要
(() => {
  const TOKEN = decodeURIComponent(location.pathname.split("/").filter(Boolean)[1] || "");
  const API = `/api/poster/t/${encodeURIComponent(TOKEN)}`;
  const RGEO = "https://mreversegeocoder.gsi.go.jp/reverse-geocoder/LonLatToAddress";
  const NAME_KEY = "poster-reporter";
  const BASE_KEY = "poster-base-layer";   // 最後に選んだ背景地図（端末に保存）
  const SURE_M = 100;      // これより近ければ「この掲示板ですか？」と1つだけ提案する
  const GAP_M = 20;        // 2番目に近い掲示板との差がこれ未満なら、候補から選んでもらう
  const MAX_SIDE = 1600;   // 送る写真の長辺（通信量を抑える）

  const $ = id => document.getElementById(id);
  const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

  let boards = [];
  let lastSig = "";
  let active = true;
  let pos = null;          // 最新のGPS位置 {lat, lon, acc}
  let address = "";
  let lastGeoPos = null;
  let lastGeoAt = 0;
  let shot = null;         // 撮影した瞬間の {canvas, pos, address, time}
  let sending = false;
  let reporter = "";
  try { reporter = localStorage.getItem(NAME_KEY) || ""; } catch (_) {}

  // ------------------------------------------------------------ 共通
  function distM(a, b) {
    const R = 6371000, r = Math.PI / 180;
    const dLat = (b.lat - a.lat) * r, dLon = (b.lon - a.lon) * r;
    const x = Math.sin(dLat / 2) ** 2 + Math.cos(a.lat * r) * Math.cos(b.lat * r) * Math.sin(dLon / 2) ** 2;
    return 2 * R * Math.asin(Math.sqrt(x));
  }
  const fmtDist = m => (m < 1000 ? `${Math.round(m)}m` : `${(m / 1000).toFixed(1)}km`);
  const fmtTime = iso => {
    if (!iso) return "";
    const d = new Date(iso);
    return `${d.getMonth() + 1}/${d.getDate()} ${d.getHours()}:${String(d.getMinutes()).padStart(2, "0")}`;
  };
  const navUrl = b => `https://www.google.com/maps/dir/?api=1&destination=${b.lat},${b.lon}`;
  const label = b => `No.${b.number}`;
  // マイマップの表の列（投票区・住所・ヒントなど）。サーバーで「名前: 値」の行から分けてある
  const fieldOf = (b, ...keys) => {
    for (const k of keys) {
      const f = (b.fields || []).find(x => x.key === k);
      if (f) return f.value;
    }
    return "";
  };
  const placeName = b => fieldOf(b, "ヒント", "場所", "設置場所", "住所")
    || (b.name !== b.number ? b.name.replace(b.number, "").replace(/^[\s\-:：.。、]+/, "") : "")
    || (b.fields && b.fields.length ? "" : (b.description || "").split("\n")[0]);
  const subInfo = b => [fieldOf(b, "住所"), fieldOf(b, "投票区")].filter(Boolean).join("　");

  // グループの色（色の見分けやすさを優先した20色）。グループ未設定は灰色
  const GROUP_COLORS = ["#e6194b", "#3cb44b", "#4363d8", "#f58231", "#911eb4", "#42d4f4", "#f032e6", "#9a6324",
    "#808000", "#000075", "#469990", "#800000", "#bfef45", "#dcbeff", "#ffe119", "#fabed4", "#aaffc3", "#ffd8b1", "#a9a9a9", "#000000"];
  const gColor = g => (g ? GROUP_COLORS[(g - 1) % GROUP_COLORS.length] : "#9e9e9e");
  const gName = g => (g ? `${g}組` : "組なし");
  const GROUP_KEY = `poster-group-${TOKEN}`;   // 自分の担当グループ（端末に保存）
  let myGroup = 0;   // 0 = すべて
  try { myGroup = parseInt(localStorage.getItem(GROUP_KEY), 10) || 0; } catch (_) {}
  const inMyGroup = b => !myGroup || b.group === myGroup;

  let toastTimer = null;
  function toast(msg, ms = 3000) {
    const t = $("toast");
    t.textContent = msg;
    t.classList.remove("hidden");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => t.classList.add("hidden"), ms);
  }
  function fatal(msg) {
    $("fatal").textContent = msg;
    $("fatal").classList.remove("hidden");
  }

  // ------------------------------------------------------------ 掲示板データ
  async function loadBoards() {
    const res = await fetch(API, { cache: "no-store" });
    if (res.status === 404) { fatal("このURLは使えません。担当者から最新のURLを受け取ってください。"); throw new Error("404"); }
    if (!res.ok) throw new Error(res.status);
    const data = await res.json();
    const sig = JSON.stringify(data);
    if (sig === lastSig) return;   // 変化がなければ描き直さない（地図のポップアップが閉じないように）
    lastSig = sig;
    boards = data.boards;
    active = data.is_active;
    $("electionName").textContent = data.name;
    document.title = `${data.name} ポスター貼り`;
    if (!active) fatal("この選挙の報告受付は終了しました。一覧と地図は見られます。");
    renderGroupSelect();
    renderAll();
  }

  function renderAll() {
    renderProgress();
    renderList();
    renderMap();
    renderNearest();
  }

  // 担当グループの選択。選ぶと進捗・一覧・地図・「いちばん近い未完了」がそのグループ中心になる
  function renderGroupSelect() {
    const groups = [...new Set(boards.map(b => b.group).filter(Boolean))].sort((a, b) => a - b);
    $("groupRow").classList.toggle("hidden", !groups.length);
    if (myGroup && !groups.includes(myGroup)) myGroup = 0;
    $("groupSel").innerHTML = '<option value="0">すべての組</option>'
      + groups.map(g => `<option value="${g}">${gName(g)}（${boards.filter(b => b.group === g).length}か所）</option>`).join("");
    $("groupSel").value = String(myGroup);
    $("groupDot").style.background = myGroup ? gColor(myGroup) : "transparent";
  }
  $("groupSel").onchange = e => {
    myGroup = parseInt(e.target.value, 10) || 0;
    try { localStorage.setItem(GROUP_KEY, String(myGroup)); } catch (_) {}
    $("groupDot").style.background = myGroup ? gColor(myGroup) : "transparent";
    fitted = false;   // 選んだグループの範囲に地図を合わせ直す
    renderAll();
  };

  // ------------------------------------------------------------ 組を回るルート提案（Googleマップ）
  // GoogleマップのURLで渡せる経由地は最大9か所（目的地を含め10か所）。それより多い組は、
  // 近い10か所ずつ案内し、回り終えたらもう一度押してもらう（完了済みは除いて現在地から計算し直す）
  const ROUTE_MAX_STOPS = 10;

  function planRoute(start, points) {
    // 近い順にたどる（最近傍法）
    const left = [...points];
    const order = [];
    let cur = start;
    while (left.length) {
      let bi = 0;
      for (let i = 1; i < left.length; i++) if (distM(cur, left[i]) < distM(cur, left[bi])) bi = i;
      cur = left.splice(bi, 1)[0];
      order.push(cur);
    }
    // 2-opt：経路が交差している区間を逆向きにして短くする（出発点は現在地で固定、終点は自由）
    const path = [start, ...order];
    const d = (a, b) => (a && b ? distM(a, b) : 0);
    let improved = true;
    for (let pass = 0; improved && pass < 50; pass++) {
      improved = false;
      for (let i = 0; i < path.length - 2; i++) {
        for (let k = i + 2; k < path.length; k++) {
          const before = d(path[i], path[i + 1]) + d(path[k], path[k + 1]);
          const after = d(path[i], path[k]) + d(path[i + 1], path[k + 1]);
          if (after + 0.01 < before) {
            path.splice(i + 1, k - i, ...path.slice(i + 1, k + 1).reverse());
            improved = true;
          }
        }
      }
    }
    return path.slice(1);
  }

  $("routeBtn").onclick = () => {
    if (!myGroup) { toast("先に「担当」で組を選んでください"); return; }
    if (!pos) { toast("現在地を取得しています。少し待ってからもう一度押してください"); return; }
    const todo = boards.filter(b => b.group === myGroup && !b.done);
    if (!todo.length) { toast(`🎉 ${gName(myGroup)}の掲示板はすべて完了しています`); return; }
    const route = planRoute(pos, todo);
    const stops = route.slice(0, ROUTE_MAX_STOPS);
    const ll = b => `${b.lat},${b.lon}`;
    const params = new URLSearchParams({
      api: "1",
      origin: `${pos.lat},${pos.lon}`,
      destination: ll(stops[stops.length - 1]),
      travelmode: "driving",
    });
    if (stops.length > 1) params.set("waypoints", stops.slice(0, -1).map(ll).join("|"));
    const rest = todo.length - stops.length;
    toast(rest > 0
      ? `近い${stops.length}か所のルートを開きます。回り終えたら、もう一度このボタンを押すと残り${rest}か所の続きを案内します`
      : `${gName(myGroup)}の未完了${stops.length}か所を回るルートを開きます`, 6000);
    window.open(`https://www.google.com/maps/dir/?${params}`, "_blank", "noopener");
  };

  function renderProgress() {
    const mine = boards.filter(inMyGroup);
    const done = mine.filter(b => b.done).length;
    $("progressLabel").textContent = myGroup ? `${gName(myGroup)}：` : "";
    $("doneCount").textContent = done;
    $("totalCount").textContent = mine.length;
    $("barFill").style.width = mine.length ? `${(done / mine.length) * 100}%` : "0";
  }

  // ------------------------------------------------------------ カメラ
  let stream = null;
  async function startCamera() {
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
      $("vfMessage").textContent = "この端末・ブラウザではカメラが使えません";
      return;
    }
    try {
      stream = await navigator.mediaDevices.getUserMedia({
        video: { facingMode: { ideal: "environment" }, width: { ideal: 1920 }, height: { ideal: 1080 } },
        audio: false,
      });
      const v = $("video");
      v.srcObject = stream;
      await v.play().catch(() => {});
      $("vfMessage").classList.add("hidden");
      $("shutter").disabled = !active;
    } catch (e) {
      $("vfMessage").textContent = e && e.name === "NotAllowedError"
        ? "カメラの使用が許可されていません。ブラウザの設定でカメラを許可してください。"
        : "カメラを起動できませんでした";
    }
  }
  function stopCamera() {
    if (stream) stream.getTracks().forEach(t => t.stop());
    stream = null;
  }
  document.addEventListener("visibilitychange", () => {
    // 画面を離れるとカメラが止まる端末があるので、戻ってきたら起動し直す
    if (document.visibilityState === "visible" && currentTab === "camera" && !shot) startCamera();
    else if (document.visibilityState === "hidden") stopCamera();
  });

  // ------------------------------------------------------------ 現在地
  function startGps() {
    if (!navigator.geolocation) { $("addr").textContent = "位置情報が使えない端末です"; return; }
    navigator.geolocation.watchPosition(p => {
      pos = { lat: p.coords.latitude, lon: p.coords.longitude, acc: p.coords.accuracy };
      $("coords").textContent = `緯度 ${pos.lat.toFixed(6)}　経度 ${pos.lon.toFixed(6)}　（精度 ±${Math.round(pos.acc)}m）`;
      renderNearest();
      updateMe();
      reverseGeocode();
    }, e => {
      $("addr").textContent = e.code === 1 ? "位置情報が許可されていません（ブラウザの設定で許可してください）" : "現在地を取得できません";
    }, { enableHighAccuracy: true, maximumAge: 3000, timeout: 20000 });
  }

  function muniName(code) {
    const arr = (window.GSI && GSI.MUNI_ARRAY) || {};
    const v = arr[code] || arr[String(parseInt(code, 10))];
    if (!v) return "";
    const p = v.split(",");
    return (p[1] || "") + (p[3] || "").replace(/　/g, "");
  }

  async function reverseGeocode() {
    if (!pos) return;
    const now = Date.now();
    // 動いていない・直前に問い合わせたばかりなら省略（無料APIへの負荷軽減）
    if (lastGeoPos && (distM(lastGeoPos, pos) < 10 || now - lastGeoAt < 4000)) return;
    lastGeoPos = { ...pos };
    lastGeoAt = now;
    try {
      const res = await fetch(`${RGEO}?lat=${pos.lat}&lon=${pos.lon}`, { cache: "no-store" });
      const r = (await res.json()).results;
      if (!r) { address = ""; $("addr").textContent = "（住所が見つかりません）"; return; }
      const lv01 = r.lv01Nm && r.lv01Nm !== "－" ? r.lv01Nm : "";
      address = muniName(r.muniCd) + lv01;
      $("addr").textContent = address || "（住所が見つかりません）";
    } catch (_) {
      lastGeoPos = null;   // 次の位置更新で再試行
    }
  }

  function sortedByDistance(from) {
    return boards.map(b => ({ b, d: distM(from, b) })).sort((x, y) => x.d - y.d);
  }

  function renderNearest() {
    if (!pos || !boards.length) return;
    const todo = sortedByDistance(pos).find(x => !x.b.done && inMyGroup(x.b));
    $("nearest").innerHTML = todo
      ? `いちばん近い未完了${myGroup ? `（${gName(myGroup)}）` : ""}：<b>${esc(label(todo.b))}</b> ${esc(placeName(todo.b))}（${fmtDist(todo.d)}） <a href="${navUrl(todo.b)}" target="_blank" rel="noopener">道案内</a>`
      : `🎉 ${myGroup ? gName(myGroup) + "の" : "すべての"}掲示板が完了しています`;
    if (currentTab === "list" && $("sortNear").checked) renderList();
  }

  // ------------------------------------------------------------ 撮影
  $("shutter").onclick = () => {
    const v = $("video");
    if (!v.videoWidth) return;
    const scale = Math.min(1, MAX_SIDE / Math.max(v.videoWidth, v.videoHeight));
    const c = document.createElement("canvas");
    c.width = Math.round(v.videoWidth * scale);
    c.height = Math.round(v.videoHeight * scale);
    c.getContext("2d").drawImage(v, 0, 0, c.width, c.height);
    shot = { canvas: c, pos: pos ? { ...pos } : null, address, time: new Date() };
    if (navigator.vibrate) navigator.vibrate(60);
    $("video").classList.add("flash");
    setTimeout(() => $("video").classList.remove("flash"), 150);
    openConfirm();
  };

  // 撮影した映像の下に、掲示板番号・住所・座標・日時を書き込んだ1枚のJPGにする
  function compose(board) {
    const src = shot.canvas;
    const W = src.width;
    const fs = Math.max(32, Math.round(W * 0.06));   // 年配の方でも読めるよう大きめ
    const pad = Math.round(fs * 0.5);
    const maxW = W - pad * 2;
    const items = [];
    if (board) items.push({ text: `${label(board)}　${placeName(board) || board.name}`, bold: true });
    items.push({ text: shot.address || "住所不明" });
    items.push({ text: shot.pos ? `緯度 ${shot.pos.lat.toFixed(6)}　経度 ${shot.pos.lon.toFixed(6)}　(±${Math.round(shot.pos.acc)}m)` : "位置情報なし" });
    const t = shot.time;
    items.push({ text: `${t.getFullYear()}/${t.getMonth() + 1}/${t.getDate()} ${t.getHours()}:${String(t.getMinutes()).padStart(2, "0")}　撮影：${reporter}` });

    // 幅に収まらない行は折り返す（全角スペースの区切りを優先し、それでも長ければ文字単位）
    const g0 = document.createElement("canvas").getContext("2d");
    const fontOf = bold => `${bold ? "bold " : ""}${fs}px sans-serif`;
    const lines = [];
    items.forEach(it => {
      g0.font = fontOf(it.bold);
      let cur = "";
      const push = () => { if (cur) lines.push({ text: cur, bold: it.bold }); cur = ""; };
      it.text.split("　").forEach(word => {
        const tryText = cur ? `${cur}　${word}` : word;
        if (g0.measureText(tryText).width <= maxW) { cur = tryText; return; }
        push();
        for (const ch of word) {
          if (g0.measureText(cur + ch).width > maxW) push();
          cur += ch;
        }
      });
      push();
    });
    const lineH = Math.round(fs * 1.3);
    const band = pad * 2 + lineH * lines.length;

    // 文字の帯も含めてスマホ画面（縦16:横9）に収まるよう、写真の上下を切り詰める。
    // 文字は小さくしない。写真は証拠用なので、中央部分が残れば足りる
    const maxTotal = Math.round(W * 16 / 9);
    const photoH = Math.min(src.height, Math.max(Math.round(W * 0.6), maxTotal - band));
    const sy = Math.round((src.height - photoH) / 2);

    const out = document.createElement("canvas");
    out.width = W;
    out.height = photoH + band;
    const g = out.getContext("2d");
    g.drawImage(src, 0, sy, W, photoH, 0, 0, W, photoH);
    g.fillStyle = "#111";
    g.fillRect(0, photoH, W, band);
    g.textBaseline = "top";
    lines.forEach((l, i) => {
      g.font = fontOf(l.bold);
      g.fillStyle = l.bold ? "#ffeb3b" : "#fff";
      g.fillText(l.text, pad, photoH + pad + i * lineH, maxW);
    });
    return new Promise(resolve => out.toBlob(resolve, "image/jpeg", 0.85));
  }

  function candidateButton(x, primary) {
    const b = x.b;
    const dist = x.d != null ? `（約${fmtDist(x.d)}）` : "";
    const doneTag = (b.group ? `<span class="tag" style="background:${gColor(b.group)};color:#fff">${gName(b.group)}</span>` : "")
      + (b.done ? '<span class="tag done">済</span>' : "");
    return `<button class="btn ${primary ? "primary big" : "cand"}" data-board="${b.id}">
      <b>${esc(label(b))}</b> ${esc(placeName(b))} ${dist} ${doneTag}</button>`;
  }

  function openConfirm() {
    shot.canvas.toBlob(blob => { $("preview").src = URL.createObjectURL(blob); }, "image/jpeg", 0.7);
    stopCamera();
    const list = shot.pos ? sortedByDistance(shot.pos) : boards.map(b => ({ b, d: null }));
    const top = list[0], second = list[1];
    const sure = shot.pos && top && top.d <= SURE_M && (!second || second.d - top.d >= GAP_M);
    let html = "";
    if (!boards.length) {
      html = '<p class="warn">掲示板が登録されていません。写真だけ送れます。</p>';
    } else if (!shot.pos) {
      html = '<p class="warn">位置情報が取れていないため、掲示板を一覧から選んでください。</p>';
    } else if (sure) {
      html = `<p class="ask">この掲示板で完了にしますか？</p>${candidateButton(top, true)}
        <button class="btn ghost" id="showOthers">ちがう掲示板を選ぶ</button>`;
    } else if (top.d > SURE_M) {
      html = `<p class="warn">近くに掲示板が見つかりません（いちばん近いもので約${fmtDist(top.d)}）。該当する掲示板を選んでください。</p>`;
    } else {
      html = '<p class="ask">近くに掲示板が複数あります。どれですか？</p>';
    }
    $("suggest").innerHTML = html;
    const others = (sure ? list.slice(1, 6) : shot.pos ? list.slice(0, 8) : list);
    $("candidates").innerHTML = others.map(x => candidateButton(x, false)).join("");
    $("candidates").classList.toggle("hidden", !!sure);
    const so = $("showOthers");
    if (so) so.onclick = () => { $("candidates").classList.remove("hidden"); so.remove(); };
    $("confirmSheet").classList.remove("hidden");
  }

  function closeConfirm() {
    $("confirmSheet").classList.add("hidden");
    if ($("preview").src) URL.revokeObjectURL($("preview").src);
    shot = null;
    startCamera();
  }

  $("confirmSheet").addEventListener("click", e => {
    const btn = e.target.closest("[data-board]");
    if (btn) send(boards.find(b => String(b.id) === btn.dataset.board));
  });
  $("noBoard").onclick = () => send(null);
  $("retake").onclick = closeConfirm;

  async function send(board) {
    if (sending || !shot) return;
    if (board && board.done && !confirm(`${label(board)} はすでに完了しています。写真を追加しますか？`)) return;
    sending = true;
    document.querySelectorAll("#confirmSheet button").forEach(b => (b.disabled = true));
    toast("送信中…", 60000);
    try {
      const blob = await compose(board);
      const fd = new FormData();
      fd.append("photo", blob, "poster.jpg");
      fd.append("reporter", reporter);
      if (shot.pos) {
        fd.append("lat", shot.pos.lat);
        fd.append("lon", shot.pos.lon);
        fd.append("accuracy", shot.pos.acc);
      }
      if (shot.address) fd.append("address", shot.address);
      if (board) fd.append("board_id", board.id);
      const res = await fetch(`${API}/photos`, { method: "POST", body: fd });
      if (!res.ok) {
        const j = await res.json().catch(() => ({}));
        throw new Error(j.detail || `エラー ${res.status}`);
      }
      if (navigator.vibrate) navigator.vibrate([80, 60, 80]);
      toast(board ? `✅ ${label(board)} を完了にしました` : "✅ 写真を送りました");
      closeConfirm();
      loadBoards().catch(() => {});
    } catch (e) {
      // 写真は手元に残っているので、電波の良いところでもう一度押してもらう
      toast(`送信できませんでした（${e.message}）。もう一度押してください。`, 6000);
    } finally {
      sending = false;
      document.querySelectorAll("#confirmSheet button").forEach(b => (b.disabled = false));
    }
  }

  // ------------------------------------------------------------ 一覧
  document.querySelectorAll('input[name="flt"]').forEach(r => (r.onchange = renderList));
  $("sortNear").onchange = renderList;

  function renderList() {
    const flt = document.querySelector('input[name="flt"]:checked').value;
    let rows = boards.map(b => ({ b, d: pos ? distM(pos, b) : null }));
    rows = rows.filter(x => inMyGroup(x.b));
    if (flt === "todo") rows = rows.filter(x => !x.b.done);
    if (flt === "done") rows = rows.filter(x => x.b.done);
    if ($("sortNear").checked && pos) rows.sort((x, y) => x.d - y.d);
    $("boardRows").innerHTML = rows.map(({ b, d }) => `
      <tr class="${b.done ? "done" : ""}" data-focus="${b.id}">
        <td class="num">${esc(b.number)}${b.group ? `<div><span class="gchip" style="background:${gColor(b.group)}">${gName(b.group)}</span></div>` : ""}</td>
        <td>${esc(placeName(b) || b.name)}
          ${subInfo(b) ? `<div class="sub">${esc(subInfo(b))}</div>` : ""}
          ${d != null ? `<div class="sub">${fmtDist(d)}　<a href="${navUrl(b)}" target="_blank" rel="noopener">道案内</a></div>` : ""}</td>
        <td class="st">${b.done ? `✅ 済<div class="sub">${esc(b.done_by)} ${fmtTime(b.done_at)}</div>` : "未"}</td>
      </tr>`).join("") || '<tr><td colspan="3" class="empty">該当なし</td></tr>';
  }
  $("boardRows").addEventListener("click", e => {
    if (e.target.closest("a")) return;
    const tr = e.target.closest("[data-focus]");
    if (!tr) return;
    showTab("map");
    const m = markers[tr.dataset.focus];
    if (m) { map.setView(m.getLatLng(), 17); m.openPopup(); }
  });

  // ------------------------------------------------------------ 地図（OpenStreetMap）
  let map = null, layer = null, meMarker = null, fitted = false;
  const markers = {};
  function renderMap() {
    if (!map) {
      map = L.map("map", { maxZoom: 19 });
      // 背景地図の切り替え。航空写真は屋根の色などを現地と見比べやすいので初期値にする
      const gsi = '<a href="https://maps.gsi.go.jp/development/ichiran.html" target="_blank">国土地理院</a>';
      const bases = {
        "航空写真": L.tileLayer("https://cyberjapandata.gsi.go.jp/xyz/seamlessphoto/{z}/{x}/{y}.jpg", {
          maxZoom: 19, maxNativeZoom: 18, attribution: gsi,
        }),
        "地理院地図": L.tileLayer("https://cyberjapandata.gsi.go.jp/xyz/std/{z}/{x}/{y}.png", {
          maxZoom: 19, maxNativeZoom: 18, attribution: gsi,
        }),
        "OpenStreetMap": L.tileLayer("https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png", {
          maxZoom: 19, attribution: '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a>',
        }),
      };
      let baseName = "航空写真";
      try { const saved = localStorage.getItem(BASE_KEY); if (bases[saved]) baseName = saved; } catch (_) {}
      bases[baseName].addTo(map);
      L.control.layers(bases, null, { collapsed: false, position: "topright" }).addTo(map);
      map.on("baselayerchange", e => { try { localStorage.setItem(BASE_KEY, e.name); } catch (_) {} });
      // 📍ボタン：現在地へ移動し、いちばん大きく拡大する
      const LocateControl = L.Control.extend({
        options: { position: "topleft" },
        onAdd() {
          const btn = L.DomUtil.create("button", "locate-btn");
          btn.type = "button";
          btn.title = "現在地へ移動";
          btn.setAttribute("aria-label", "現在地へ移動");
          btn.textContent = "📍";
          L.DomEvent.disableClickPropagation(btn);
          L.DomEvent.on(btn, "click", () => {
            if (!pos) { toast("現在地を取得しています。少し待ってからもう一度押してください"); return; }
            map.setView([pos.lat, pos.lon], map.getMaxZoom());
          });
          return btn;
        },
      });
      new LocateControl().addTo(map);
      layer = L.layerGroup().addTo(map);
      map.setView([34.95, 137.17], 13);
    }
    layer.clearLayers();
    // 自分の組を手前に描くため、ほかの組を先に置く
    const ordered = [...boards.filter(b => !inMyGroup(b)), ...boards.filter(inMyGroup)];
    ordered.forEach(b => {
      const photos = b.photo_ids.map(id => `<a href="${API}/photos/${id}.jpg" target="_blank"><img src="${API}/photos/${id}.jpg" loading="lazy"></a>`).join("");
      const color = gColor(b.group);
      const mine = inMyGroup(b);
      // 未完了＝組の色で塗りつぶし、完了＝白抜き（組の色の太い縁）。担当以外の組は小さく薄く
      const style = b.done
        ? { radius: mine ? 8 : 5, weight: mine ? 4 : 2, color, fillColor: "#fff", fillOpacity: 1 }
        : { radius: mine ? 10 : 6, weight: 2, color: "#fff", fillColor: color, fillOpacity: 1 };
      if (!mine) { style.opacity = 0.35; style.fillOpacity = 0.35; }
      const fields = (b.fields || []).map(f => `<div class="pf"><span>${esc(f.key)}</span>${esc(f.value)}</div>`).join("");
      const m = L.circleMarker([b.lat, b.lon], style).bindPopup(`
        <b>${esc(label(b))}</b>${b.group ? ` <span class="gchip" style="background:${color}">${gName(b.group)}</span>` : ""}<br>
        ${fields || esc(placeName(b))}
        <div style="margin-top:4px">${b.done ? `✅ ${esc(b.done_by)} ${fmtTime(b.done_at)}` : "未完了"}</div>
        <a href="${navUrl(b)}" target="_blank" rel="noopener">道案内（Googleマップ）</a>
        <div class="popup-photos">${photos}</div>`);
      m.bindTooltip(esc(b.number), { permanent: false, direction: "top" });
      m.addTo(layer);
      markers[b.id] = m;
    });
    const target = boards.filter(inMyGroup);
    if (!fitted && target.length) {
      map.fitBounds(L.latLngBounds(target.map(b => [b.lat, b.lon])), { padding: [24, 24], maxZoom: 17 });
      fitted = true;
    }
    renderLegend();
    updateMe();
  }

  function renderLegend() {
    const groups = [...new Set(boards.map(b => b.group).filter(Boolean))].sort((a, b) => a - b);
    const chips = groups.map(g => `<span class="lg${myGroup && g !== myGroup ? " dim" : ""}"><span class="dot" style="background:${gColor(g)}"></span>${gName(g)}</span>`).join("");
    const base = groups.length ? "" : '<span class="lg"><span class="dot" style="background:#9e9e9e"></span>掲示板</span>';
    $("legend").innerHTML = `${chips}${base}
      <div class="lg-line">●塗りつぶし＝未完了　○白抜き＝完了　<span class="dot me"></span>現在地</div>`;
  }
  function updateMe() {
    if (!map || !pos) return;
    if (!meMarker) meMarker = L.circleMarker([pos.lat, pos.lon], { radius: 7, color: "#fff", weight: 3, fillColor: "#1565c0", fillOpacity: 1 }).addTo(map);
    else meMarker.setLatLng([pos.lat, pos.lon]);
  }

  // ------------------------------------------------------------ タブ・名前
  let currentTab = "camera";
  function showTab(name) {
    currentTab = name;
    document.querySelectorAll(".tab").forEach(t => t.classList.toggle("active", t.dataset.tab === name));
    document.querySelectorAll(".pane").forEach(p => p.classList.toggle("active", p.id === `tab-${name}`));
    if (name === "camera") startCamera(); else stopCamera();
    if (name === "map" && map) setTimeout(() => map.invalidateSize(), 50);
    if (name === "list") { renderList(); measureSticky(); }
  }
  document.querySelectorAll(".tab").forEach(t => (t.onclick = () => showTab(t.dataset.tab)));

  function askName() {
    $("nameInput").value = reporter;
    $("nameSheet").classList.remove("hidden");
    setTimeout(() => $("nameInput").focus(), 100);
  }
  $("nameOk").onclick = () => {
    const v = $("nameInput").value.trim();
    if (!v) { $("nameInput").focus(); return; }
    reporter = v;
    try { localStorage.setItem(NAME_KEY, v); } catch (_) {}
    $("reporterName").textContent = v;
    $("nameSheet").classList.add("hidden");
  };
  $("nameInput").addEventListener("keydown", e => { if (e.key === "Enter") $("nameOk").click(); });
  $("changeName").onclick = askName;

  // 上部の帯と絞り込み欄の高さを測り、一覧の固定位置（CSSの --topbar-h, --tools-h）に使う
  function measureSticky() {
    const root = document.documentElement.style;
    root.setProperty("--topbar-h", `${document.querySelector(".topbar").offsetHeight}px`);
    root.setProperty("--tools-h", `${document.querySelector(".list-tools").offsetHeight}px`);
  }
  if (window.ResizeObserver) {
    const ro = new ResizeObserver(measureSticky);
    ro.observe(document.querySelector(".topbar"));
    ro.observe(document.querySelector(".list-tools"));
  }
  window.addEventListener("resize", measureSticky);
  measureSticky();

  // ------------------------------------------------------------ 開始
  $("reporterName").textContent = reporter;
  if (!reporter) askName();
  loadBoards().then(() => { startCamera(); startGps(); }).catch(() => {});
  setInterval(() => { if (document.visibilityState === "visible" && !shot) loadBoards().catch(() => {}); }, 60000);
})();
