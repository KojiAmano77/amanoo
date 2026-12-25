// あいさつ回り（/visit）。活動記録マップと同じログインを使う
(() => {
  const token = localStorage.getItem("access_token");
  if (!token) { location.href = "/login"; return; }

  const $ = id => document.getElementById(id);
  const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const COLORS = ["#1565c0", "#c62828", "#2e7d32", "#7b1fa2", "#e65100", "#00838f", "#ad1457", "#5d4037", "#558b2f", "#283593"];
  const color = i => COLORS[i % COLORS.length];
  const GEO_LABEL = { near: "近くの番地の位置", town: "町の中心の位置", none: "位置が不明" };
  const NONE = "";   // 学区が決まらなかった人のグループ

  let lists = [], list = null, people = new Map();
  let district = null;       // 表示中の小学校区（null は一覧）
  let course = 0;
  let focusStop = null;
  let picking = null;        // 位置を直している人のid
  let editingAddr = null;    // 住所を書き換えている人のid
  let minutes = Number(localStorage.getItem("visit_minutes")) || 5;
  let perCourse = 25, onlyUnvisited = false;
  let busy = false;

  let toastTimer = null;
  function toast(msg, ms = 3500) {
    $("toast").textContent = msg;
    $("toast").hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => { $("toast").hidden = true; }, ms);
  }

  async function api(url, options = {}) {
    const headers = { Authorization: `Bearer ${token}` };
    if (options.json !== undefined) {
      headers["Content-Type"] = "application/json";
      options = { ...options, body: JSON.stringify(options.json) };
    }
    const res = await fetch(url, { ...options, headers, cache: "no-store" });
    if (res.status === 401) {
      localStorage.removeItem("access_token");
      location.href = "/login";
      throw new Error("ログインし直してください");
    }
    if (!res.ok) {
      const j = await res.json().catch(() => ({}));
      throw new Error(typeof j.detail === "string" ? j.detail : `エラー ${res.status}`);
    }
    return res.status === 204 ? null : res.json();
  }

  // ---------------------------------------------------------------- 地図

  const gsi = '<a href="https://maps.gsi.go.jp/development/ichiran.html" target="_blank">国土地理院</a>';
  const credit = ' | 住所の位置: 国土交通省 位置参照情報 | 道路: &copy; <a href="https://www.openstreetmap.org/copyright" target="_blank">OpenStreetMap</a>';
  const bases = {
    "地理院地図": L.tileLayer("https://cyberjapandata.gsi.go.jp/xyz/std/{z}/{x}/{y}.png", { maxZoom: 19, maxNativeZoom: 18, attribution: gsi + credit }),
    "航空写真": L.tileLayer("https://cyberjapandata.gsi.go.jp/xyz/seamlessphoto/{z}/{x}/{y}.jpg", { maxZoom: 19, maxNativeZoom: 18, attribution: gsi + credit }),
  };
  const map = L.map("map", { layers: [bases["地理院地図"]] }).setView([34.93, 137.17], 12);
  L.control.layers(bases).addTo(map);
  L.control.scale({ imperial: false }).addTo(map);
  const pins = L.layerGroup().addTo(map);
  let borders = null;

  const districtStyle = f => (f.properties.A27_007 === district
    ? { color: "#d81b60", weight: 3, fillOpacity: .04, fillColor: "#d81b60" }
    : { color: "#555", weight: 1.2, fillOpacity: 0 });

  async function loadBorders() {
    // 活動記録マップの「小学校区」と同じデータ
    const res = await fetch("/static/school_districts.geojson?v=20260823");
    if (!res.ok) throw new Error("学区データを読み込めません");
    borders = L.geoJSON(await res.json(), {
      style: districtStyle,
      interactive: false,
      onEachFeature: (f, layer) => layer.bindTooltip(f.properties.A27_007.replace("小学校", "小"), { permanent: true, direction: "center", className: "district-name" }),
    }).addTo(map);
    const showNames = () => $("map").querySelectorAll(".district-name").forEach(el => { el.style.display = map.getZoom() >= 13 ? "" : "none"; });
    map.on("zoomend", showNames);
    showNames();
  }

  const isDone = p => p.status === "done";
  // 訪問したときの反応（後で集計する）。「名簿」は後援会名簿に住所・氏名を書いてもらえたか（反応とは別）
  const REACTIONS = ["◎", "〇", "△", "レ", "×"];
  function tallyHtml(ps) {
    const n = REACTIONS.map(r => [r, ps.filter(p => p.reaction === r).length]);
    const roster = ps.filter(p => p.roster_obtained).length;
    if (!roster && n.every(([, c]) => !c)) return "";
    return `<div class="tally">${n.map(([r, c]) => `<span>${r} ${c}</span>`).join("")}<span>名簿 ${roster}</span></div>`;
  }
  const stopFinished = s => s.people.every(id => isDone(people.get(id)));

  function pinIcon(text, bg, finished, size = 28) {
    return L.divIcon({ className: "", iconSize: [size, size], html: `<div class="pin${finished ? " finished" : ""}" style="width:${size}px;height:${size}px;background:${bg}">${esc(text)}</div>` });
  }

  function drawMap(fit) {
    pins.clearLayers();
    if (borders) borders.setStyle(districtStyle);
    if (!list) return;
    const bounds = [];
    const route = district === null ? null : routeOf(district);
    if (route) {
      route.courses.forEach((c, ci) => {
        const active = ci === course;
        const line = c.legs.map(l => l.line);
        if (line.length) {
          if (active) L.polyline(line, { color: "#fff", weight: 9, opacity: .9, interactive: false }).addTo(pins);
          L.polyline(line, { color: color(ci), weight: active ? 5 : 3, opacity: active ? .9 : .3, interactive: false }).addTo(pins);
        }
        c.stops.forEach((s, si) => {
          if (active) bounds.push([s.lat, s.lon]);
          const m = L.marker([s.lat, s.lon], {
            icon: active ? pinIcon(si + 1, color(ci), stopFinished(s)) : pinIcon("", color(ci), true, 12),
            zIndexOffset: active ? 1000 - si : 0,
          }).addTo(pins);
          m.on("click", e => { if (picking !== null) return placeAt(e.latlng); course = ci; showStop(si); });
        });
      });
      // ルートを作った後に位置を直した人（またはルートに入っていない人）は、番号ピンが元の場所のままなので別に示す
      const at = new Map();
      route.courses.forEach(c => c.stops.forEach(s => s.people.forEach(id => at.set(id, s))));
      people.forEach(p => {
        if (p.lat === null || (p.district ?? NONE) !== district) return;
        const s = at.get(p.id);
        if (s && Math.abs(s.lat - p.lat) < 1e-6 && Math.abs(s.lon - p.lon) < 1e-6) return;
        if (s) L.polyline([[s.lat, s.lon], [p.lat, p.lon]], { color: "#e65100", weight: 2, dashArray: "4 4", interactive: false }).addTo(pins);
        L.circleMarker([p.lat, p.lon], { radius: 8, color: "#fff", weight: 2, fillColor: "#e65100", fillOpacity: 1 })
          .bindPopup(`<b>${esc(p.name)}</b><br>直した位置です。ルートにはまだ入っていません。<br>「ルートを作り直す」で反映されます。`).addTo(pins);
      });
    } else {
      const names = districtNames();
      people.forEach(p => {
        if (p.lat === null || (district !== null && (p.district ?? NONE) !== district)) return;
        bounds.push([p.lat, p.lon]);
        L.circleMarker([p.lat, p.lon], { radius: 6, color: "#fff", weight: 1.5, fillColor: color(names.indexOf(p.district ?? NONE)), fillOpacity: isDone(p) ? .35 : .95 })
          .bindPopup(`<b>${esc(p.name)}</b><br>${esc(p.address)} ${esc(p.building)}<br>${esc(p.district ?? "学区不明")}`).addTo(pins);
      });
    }
    if (fit && bounds.length) {
      map.invalidateSize();
      map.fitBounds(bounds, { padding: [40, 40], maxZoom: 17, animate: false });   // 動きが重なると途中の縮尺で止まるため
    }
  }

  // 現在地：ページを開いたときから青い●で表示し、動きに合わせて追いかける。
  // ボタンを押すと、現在地を地図の真ん中にする（開いたときは名簿の場所を見せたいので、勝手には動かさない）
  let watchId = null, me = null, centerNext = false;
  function startLocate(byUser) {
    if (!navigator.geolocation) return byUser && toast("この端末では現在地を使えません");
    centerNext = byUser;
    if (watchId !== null) return;
    watchId = navigator.geolocation.watchPosition(pos => {
      const at = [pos.coords.latitude, pos.coords.longitude];
      if (me) me.setLatLng(at);
      else me = L.circleMarker(at, { radius: 9, color: "#fff", weight: 3, fillColor: "#2979ff", fillOpacity: 1, interactive: false }).addTo(map);
      if (centerNext) {
        centerNext = false;
        map.setView(at, Math.max(map.getZoom(), 16));
      }
    }, err => {
      // 許可されていないときは止める（次にボタンを押したときにもう一度試す）。知らせるのはボタンを押したときだけ
      if (err.code === err.PERMISSION_DENIED) {
        navigator.geolocation.clearWatch(watchId);
        watchId = null;
        if (me) { me.remove(); me = null; }
      }
      if (centerNext) {
        centerNext = false;
        toast("現在地を取得できません。位置情報の許可を確認してください");
      }
    }, { enableHighAccuracy: true, maximumAge: 5000 });
  }
  $("locateBtn").onclick = () => {
    if (me) return map.setView(me.getLatLng(), Math.max(map.getZoom(), 16));
    startLocate(true);
  };
  startLocate(false);

  // ---------------------------------------------------------------- 左の欄

  const routeOf = name => list.routes.find(r => r.district === name);
  const inDistrict = name => [...people.values()].filter(p => (p.district ?? NONE) === name);

  function districtNames() {
    const count = new Map();
    people.forEach(p => count.set(p.district ?? NONE, (count.get(p.district ?? NONE) || 0) + 1));
    return [...count.keys()].sort((a, b) => (a === NONE) - (b === NONE) || count.get(b) - count.get(a) || a.localeCompare(b, "ja"));
  }

  const km = m => (m / 1000).toFixed(1) + "km";
  const duration = sec => { const m = Math.round(sec / 60); return m < 60 ? `${m}分` : `${Math.floor(m / 60)}時間${m % 60 ? `${m % 60}分` : ""}`; };
  const sum = (a, f) => a.reduce((t, x) => t + f(x), 0);

  function personHtml(p) {
    const chips = [p.rank, p.age && `${p.age}歳`, p.tag].filter(Boolean).map(t => `<span class="chip">${esc(t)}</span>`);
    if (GEO_LABEL[p.geo_level]) chips.push(`<span class="chip warn-chip">${GEO_LABEL[p.geo_level]}</span>`);
    if (p.near_border) chips.push('<span class="chip warn-chip">学区の境目</span>');
    const when = p.visited_at ? `${new Date(p.visited_at).toLocaleString("ja-JP", { month: "numeric", day: "numeric", hour: "numeric", minute: "2-digit" })} ${p.visited_by ?? ""}` : "";
    return `<div class="person" data-person="${p.id}">
      <div><span class="name">${esc(p.name)}</span> ${p.kana ? `<small>${esc(p.kana)}</small>` : ""} ${chips.join(" ")}</div>
      ${editingAddr === p.id ? `<div class="addr-edit">
          ${p.address_parts && list.address_fields
            // 名簿の住所の列ごとに書き換える（書き出したときに、元の名簿の同じ列に入る）
            ? list.address_fields.map(([key, label]) => `<label>${esc(label)}<input type="text" data-part="${key}" maxlength="255" value="${esc(p.address_parts[key])}"></label>`).join("")
            : `<label>住所<input type="text" name="address" maxlength="255" value="${esc(p.address)}"></label>
               <label>建物・部屋<input type="text" name="building" maxlength="255" value="${esc(p.building)}"></label>`}
          <p class="note">住所を書き換えても、地図の位置は変わりません。位置は「位置を直す」で直してください。</p>
          <div class="row"><button class="btn primary" data-act="addrSave">保存</button><button class="btn" data-act="addrCancel">やめる</button></div></div>`
        : `<div class="addr">${esc(p.address)} ${esc(p.building)}${p.address_edited ? ' <span class="chip">書き換え済み</span>' : ""} <button class="link-btn" data-act="addrEdit">住所を書き換える</button></div>`}
      ${p.memo ? `<div class="memo">${esc(p.memo)}</div>` : ""}
      ${p.visit_note ? `<div class="memo">📝 ${esc(p.visit_note)}</div>` : ""}
      ${when ? `<div class="leg">${esc(when)}</div>` : ""}
      <div class="row">
        <button class="btn ${p.status === "done" ? "on" : ""}" data-act="done">訪問済み</button>
        <button class="btn absent ${p.status === "absent" ? "on" : ""}" data-act="absent">不在</button>
        <button class="btn" data-act="note">メモ</button>
        <button class="btn" data-act="move">位置を直す</button>
      </div>
      ${p.status === "done" || p.reaction || p.roster_obtained ? `<div class="row result">
        <label>反応 <select data-field="reaction">${["", ...REACTIONS].map(r => `<option value="${r}" ${p.reaction === r ? "selected" : ""}>${r || "－"}</option>`).join("")}</select></label>
        <label>名簿 <select data-field="roster_obtained"><option value="">－</option><option value="1" ${p.roster_obtained ? "selected" : ""}>取得</option></select></label>
      </div>` : ""}</div>`;
  }

  function overviewHtml() {
    const all = [...people.values()], names = districtNames();
    const rough = all.filter(p => GEO_LABEL[p.geo_level]), border = all.filter(p => p.near_border && !GEO_LABEL[p.geo_level]);
    return `<h2>小学校区ごとの人数</h2>
      <p class="note">全${all.length}人 ／ 訪問済み ${all.filter(isDone).length}人。学区を押すと、名簿と回る順番が出ます。</p>
      ${tallyHtml(all)}
      <div class="box"><b>結果を書き出す</b>
        <p class="note">${list.address_fields
          ? "読み込んだ名簿と同じ列・同じ順に、書き換えた住所を入れて出します。右端に小学校区・回る順・訪問結果・訪問メモ・位置（緯度・経度）の列を足しています。スマート選挙に読み込み直すときに右端の列が邪魔なら、消してから読み込んでください。"
          : "この名簿は、元の名簿の列の並びを覚える仕組みを入れる前に読み込んだため、決まった列（氏名・住所など）で出します。元の様式で出すには、名簿を読み込み直してください。"}</p>
        <div class="row"><button class="btn" data-export="xlsx">Excel（.xlsx）</button><button class="btn" data-export="csv">CSV</button><button class="btn" data-export="kml">Googleマイマップ用（KML）</button></div>
        <p class="note">Excelには「学区別の集計」のシートも付きます。KMLはGoogleマイマップの「インポート」で読み込めます（訪問済み＝緑、不在＝橙、未訪問＝青）。</p></div>
      <div class="row"><button class="btn" data-act="csv">学区・回る順の一覧をCSVで保存</button></div>
      <p class="note">名簿は個人情報です。回り終えたら、上の「名簿を削除」で消してください。書き出したファイルも、使い終えたら端末から消してください。マイマップに読み込んだときは、地図の共有の範囲に気をつけてください。</p>
      ${names.map((n, i) => {
        const ps = inDistrict(n);
        return `<button class="district" data-district="${esc(n)}"><span class="dot" style="background:${color(i)}"></span>
          <b>${esc(n || "学区が分からない人")}</b><small>${routeOf(n) ? "ルートあり・" : ""}済 ${ps.filter(isDone).length}</small>${ps.length}人</button>`;
      }).join("")}
      ${rough.length + border.length ? `<details class="box"><summary>位置や学区の確認をおすすめする人（${rough.length + border.length}人）</summary>
        <p class="note">番地が地図データに無く、おおよその位置になっている人（${rough.length}人）と、学区の境目から約40m以内の人（${border.length}人）です。違っていたら「位置を直す」で直せます。学区も自動で変わります。</p>
        ${rough.concat(border).map(p => `<div class="leg">${esc(p.district ?? "学区不明")}</div>${personHtml(p)}`).join("")}</details>` : ""}`;
  }

  function settingsHtml(route) {
    return `<div class="box">
      <label>1コース <input type="number" id="perCourse" min="3" max="200" value="${perCourse}"> 軒まで</label>
      <div class="row"><label><input type="checkbox" id="onlyUnvisited" ${onlyUnvisited ? "checked" : ""}> 訪問済みの人を除く</label></div>
      <button class="btn primary" data-act="route" ${busy ? "disabled" : ""}>${busy ? "計算中…" : route ? "ルートを作り直す" : "ルートを作る"}</button>
    </div>`;
  }

  // Googleマップの経路リンクは「目的地1＋経由地9」の10か所まで。出発地は省くと現在地になる。
  // 訪問済み・不在の場所は飛ばし、まだの場所を順番どおり先頭から10か所渡す。
  const NAV_MAX = 10;
  function courseNavHtml(c) {
    const left = c.stops.map((s, i) => ({ s, i })).filter(x => !stopFinished(x.s));
    if (!left.length) return '<button class="btn nav" disabled>Googleマップでコースをナビ（全部回りました）</button>';
    const go = left.slice(0, NAV_MAX), pt = x => `${(+x.s.lat).toFixed(6)},${(+x.s.lon).toFixed(6)}`;
    const url = "https://www.google.com/maps/dir/?api=1&travelmode=driving"
      + `&destination=${pt(go[go.length - 1])}`
      + (go.length > 1 ? `&waypoints=${encodeURIComponent(go.slice(0, -1).map(pt).join("|"))}` : "");
    const first = go[0].i + 1, last = go[go.length - 1].i + 1;
    const range = go.length === c.stops.length ? "" : first === last ? `${first}番` : `${first}〜${last}番の未訪問${go.length}か所`;
    return `<a class="btn nav" target="_blank" rel="noopener noreferrer" href="${url}">Googleマップでコースをナビ${range ? `<small>（${range}）</small>` : ""}</a>
      ${left.length > NAV_MAX ? `<span class="note nav-note">Googleマップは10か所までなので、回り終えたらもう一度押すと続きが出ます</span>` : ""}`;
  }

  function districtHtml() {
    const ps = inDistrict(district), route = district === NONE ? null : routeOf(district);
    let html = `<button class="btn" data-act="back">← 学区の一覧</button>
      <h2>${esc(district || "学区が分からない人")}（${ps.length}人・訪問済み ${ps.filter(isDone).length}人）</h2>${tallyHtml(ps)}`;
    if (district === NONE) return html + '<p class="note">「位置を直す」で場所を指定すると、学区に入ります。</p>' + `<div class="box">${ps.map(personHtml).join("")}</div>`;
    if (!route) return html + settingsHtml(null) + `<div class="box">${ps.map(personHtml).join("")}</div>`;

    const c = route.courses[course], inRoute = new Set(route.courses.flatMap(x => x.stops.flatMap(s => s.people)));
    const missing = ps.filter(p => !inRoute.has(p.id) && !isDone(p));
    const drive = sum(c.legs, l => l.sec), homes = sum(c.stops, s => s.homes);
    if (route.stale || missing.length) html += '<div class="warn">ルートを作った後に、位置が変わった人やルートに入っていない人がいます。「ルートを作り直す」を押してください。</div>';
    html += `<div class="tabs">${route.courses.map((x, i) => `<button class="btn ${i === course ? "active" : ""}" data-course="${i}"
        style="border-color:${color(i)};${i === course ? `background:${color(i)}` : ""}">コース${i + 1}（${sum(x.stops, s => s.homes)}軒）${x.stops.every(stopFinished) ? " ✓" : ""}</button>`).join("")}
        ${courseNavHtml(c)}</div>
      <div class="box"><b>コース${course + 1}</b>：${homes}軒・走行 ${km(sum(c.legs, l => l.m))}・運転 約${duration(drive)}
        <div class="row"><label>1軒あたり <input type="number" id="minutes" min="0" max="60" value="${minutes}"> 分</label> → 合計 約<b>${duration(drive + homes * minutes * 60)}</b></div>
        <div class="row"><button class="btn" data-act="csv">この学区の名簿をCSVで保存</button></div></div>`;
    html += c.stops.map((s, i) => `<div class="stop ${stopFinished(s) ? "finished" : ""} ${focusStop === i ? "focus" : ""}" data-stop="${i}">
      <button class="num" data-act="focus" style="background:${color(course)}" title="地図で見る">${i + 1}</button>
      <div class="stop-body"><div class="row" style="margin:0;justify-content:space-between">
        <span class="leg">${!i ? "出発点" : c.legs[i - 1].m < 20 ? "前の場所のすぐ近く" : `前から ${c.legs[i - 1].m}m`}${s.homes > 1 ? `・この付近に${s.homes}軒` : ""}</span>
        <a class="btn" target="_blank" rel="noopener noreferrer" href="https://www.google.com/maps/dir/?api=1&travelmode=driving&destination=${s.lat},${s.lon}">GoogleMapでナビ</a></div>
        ${s.people.map(id => personHtml(people.get(id))).join("")}</div></div>`).join("");
    return html + `<h2>ルートの作り直し</h2>${settingsHtml(route)}`;
  }

  function render({ fit = false, top = false } = {}) {
    const n = lists.length;
    $("listSelect").hidden = !n;
    $("listSelect").innerHTML = lists.map(l => `<option value="${l.id}" ${list && l.id === list.id ? "selected" : ""}>${esc(l.name)}（${l.total}人）</option>`).join("");
    $("deleteBtn").hidden = !(list && lists.find(l => l.id === list.id)?.can_delete);
    const scroll = $("panel").scrollTop, opened = $("panel").querySelector("details")?.open;
    $("panel").innerHTML = !list
      ? `<h2>名簿を読み込んでください</h2><p class="note">上の「スマート選挙名簿を読み込む」で、個人名簿登録用のExcel（.xlsx）かCSVを選ぶと、小学校区ごとに自動で分かれます。<br>
         ほかの名簿でも、見出しに「氏名」「住所」の列があれば使えます。</p>`
      : district === null ? overviewHtml() : districtHtml();
    if (opened && $("panel").querySelector("details")) $("panel").querySelector("details").open = true;
    $("panel").scrollTop = top ? 0 : scroll;
    drawMap(fit);
  }

  function showStop(i) {
    focusStop = i;
    render();
    $("panel").querySelector(`[data-stop="${i}"]`)?.scrollIntoView({ block: "center", behavior: "smooth" });
  }

  // ---------------------------------------------------------------- 操作

  const run = fn => async (...args) => { try { await fn(...args); } catch (e) { toast(e.message, 6000); } };

  async function openList(id) {
    stopPicking();
    list = await api(`/api/visit/lists/${id}`);
    people = new Map(list.people.map(p => [p.id, p]));
    district = null; course = 0; focusStop = null; editingAddr = null;
    localStorage.setItem("visit_list", id);
    render({ fit: true, top: true });
  }

  async function loadLists(openId) {
    lists = await api("/api/visit/lists");
    $("uploadBtn").hidden = false;
    const id = openId ?? Number(localStorage.getItem("visit_list"));
    const target = lists.find(l => l.id === id) ?? lists[0];
    if (target) return openList(target.id);
    list = null; people = new Map(); district = null;
    render();
  }

  async function updatePerson(id, json) {
    people.set(id, await api(`/api/visit/people/${id}`, { method: "PUT", json }));
    return people.get(id);
  }

  let pickMark = null;         // 位置を直している人の、今の位置の印
  function stopPicking() {
    picking = null;
    $("pickBar").hidden = true;
    $("pickCross").hidden = true;
    map.getContainer().style.cursor = "";
    if (pickMark) { pickMark.remove(); pickMark = null; }
  }
  $("pickCancel").onclick = stopPicking;
  // スマホでは指で地図を押すと少しずれたり、地図が動いて「押した」と見なされないことがあるため、
  // 地図を動かして中央の＋を合わせ「ここにする」でも指定できるようにしている
  $("pickHere").onclick = () => placeAt(map.getCenter());
  const placeAt = run(async latlng => {
    if (picking === null) return;
    const id = picking, before = people.get(id).district;
    stopPicking();
    const p = await updatePerson(id, { lat: latlng.lat, lon: latlng.lng });
    list.routes.forEach(r => { if (r.district === before || r.district === p.district) r.stale = true; });
    render();
    toast(`${p.name}さんの位置を直しました（${p.district ?? "学区の外"}）${routeOf(p.district ?? NONE) ? "。ルートへの反映は「ルートを作り直す」で" : ""}`, 5000);
  });
  map.on("click", e => placeAt(e.latlng));

  function saveCsv() {
    const place = new Map();
    list.routes.forEach(r => r.courses.forEach((c, ci) => c.stops.forEach((s, si) => s.people.forEach(id => {
      if (people.get(id).district === r.district) place.set(id, [ci + 1, si + 1]);
    }))));
    const order = districtNames();
    const rows = [...people.values()].filter(p => district === null || (p.district ?? NONE) === district)
      .map((p, i) => ({ p, i, at: place.get(p.id) ?? ["", ""] }))
      .sort((a, b) => order.indexOf(a.p.district ?? NONE) - order.indexOf(b.p.district ?? NONE)
        || (a.at[0] || 999) - (b.at[0] || 999) || (a.at[1] || 999) - (b.at[1] || 999) || a.i - b.i);
    // Excelが計算式として扱わないよう、= などで始まる値には ' を付ける
    const cell = v => `"${String(v ?? "").replace(/^[=+@-]/, "'$&").replace(/"/g, '""')}"`;
    const status = { done: "訪問済み", absent: "不在" };
    const lines = [["小学校区", "コース", "順番", "氏名", "カナ", "ランク", "年齢", "郵便番号", "住所", "建物・部屋", "メモ", "その他", "訪問", "反応", "名簿", "訪問メモ", "位置の確認"],
      ...rows.map(({ p, at }) => [p.district ?? "不明", ...at, p.name, p.kana, p.rank, p.age, p.zipcode, p.address, p.building, p.memo, p.tag,
        status[p.status], p.reaction, p.roster_obtained ? "取得" : "", p.visit_note, [GEO_LABEL[p.geo_level], p.near_border && "学区の境目"].filter(Boolean).join("・")])];
    const a = document.createElement("a");
    a.href = URL.createObjectURL(new Blob(["﻿" + lines.map(l => l.map(cell).join(",")).join("\r\n")], { type: "text/csv" }));
    a.download = `${list.name}_${district === null ? "小学校区別" : district || "学区不明"}.csv`;
    a.click();
    setTimeout(() => URL.revokeObjectURL(a.href), 10000);
  }

  // 書き出し（サーバーで作る。元の名簿の行はブラウザに送っていないため）
  async function exportList(fmt, el) {
    el.disabled = true;
    try {
      const res = await fetch(`/api/visit/lists/${list.id}/export?fmt=${fmt}`, { headers: { Authorization: `Bearer ${token}` }, cache: "no-store" });
      if (!res.ok) {
        const j = await res.json().catch(() => ({}));
        throw new Error(typeof j.detail === "string" ? j.detail : `エラー ${res.status}`);
      }
      const name = decodeURIComponent((res.headers.get("Content-Disposition") || "").match(/filename\*=UTF-8''([^;]+)/)?.[1] || `visit.${fmt}`);
      const a = document.createElement("a");
      a.href = URL.createObjectURL(await res.blob());
      a.download = name;
      document.body.appendChild(a);
      a.click();
      a.remove();
      setTimeout(() => URL.revokeObjectURL(a.href), 10000);
    } finally { el.disabled = false; }
  }

  async function makeRoute() {
    busy = true;
    const listId = list.id, name = district;
    perCourse = Number($("perCourse").value) || perCourse;
    render();
    toast("道順を計算しています。人数の多い学区は1分ほどかかることがあります…", 60000);
    try {
      const route = await api(`/api/visit/lists/${listId}/routes`, { method: "POST", json: { district: name, per_course: perCourse, only_unvisited: onlyUnvisited } });
      if (list?.id !== listId) return;
      list.routes = list.routes.filter(r => r.district !== name).concat(route);
      if (district === name) { course = 0; focusStop = null; }
      toast(`${name}のルートができました（${route.courses.length}コース）`);
    } finally {
      busy = false;
      render({ fit: district === name, top: district === name });
    }
  }

  $("panel").addEventListener("click", run(async e => {
    const el = e.target.closest("button");
    if (!el) return;
    if (el.dataset.district !== undefined) {
      district = el.dataset.district; course = 0; focusStop = null;
      perCourse = routeOf(district)?.per_course ?? perCourse;
      return render({ fit: true, top: true });
    }
    if (el.dataset.course !== undefined) {
      course = Number(el.dataset.course); focusStop = null;
      return render({ fit: true });
    }
    if (el.dataset.export) return exportList(el.dataset.export, el);
    const act = el.dataset.act;
    if (act === "back") { district = null; focusStop = null; return render({ fit: true, top: true }); }
    if (act === "csv") return saveCsv();
    if (act === "route") return makeRoute();
    if (act === "focus") {
      const i = Number(el.closest("[data-stop]").dataset.stop), s = routeOf(district).courses[course].stops[i];
      focusStop = i;
      render();
      return map.setView([s.lat, s.lon], 17);
    }
    const id = Number(el.closest("[data-person]")?.dataset.person), p = people.get(id);
    if (!p) return;
    if (act === "done" || act === "absent") {
      el.disabled = true;
      try { await updatePerson(id, { status: p.status === act ? "" : act }); } finally { render(); }
    } else if (act === "addrEdit") {
      editingAddr = id;
      render();
      $("panel").querySelector(`[data-person="${id}"] .addr-edit input`)?.focus();
    } else if (act === "addrCancel") {
      editingAddr = null;
      render();
    } else if (act === "addrSave") {
      const box = el.closest(".addr-edit"), parts = box.querySelectorAll("[data-part]");
      let change;
      if (parts.length) {
        change = { address_parts: Object.fromEntries([...parts].map(i => [i.dataset.part, i.value])) };
        if (![...parts].some(i => i.value.trim() && !["address4", "address5"].includes(i.dataset.part))) return toast("住所を入れてください");
      } else {
        change = { address: box.querySelector("input[name=address]").value.trim(), building: box.querySelector("input[name=building]").value };
        if (!change.address) return toast("住所を入れてください");
      }
      el.disabled = true;
      try {
        await updatePerson(id, change);
        editingAddr = null;
        toast(`${p.name}さんの住所を書き換えました（地図の位置はそのままです）`);
      } finally { render(); }
    } else if (act === "note") {
      const note = prompt(`${p.name}さんの訪問メモ`, p.visit_note ?? "");
      if (note !== null) { await updatePerson(id, { visit_note: note }); render(); }
    } else if (act === "move") {
      picking = id;
      $("pickText").textContent = `${p.name}さん（${p.address}）の正しい場所を地図で押すか、地図を動かして＋を合わせ「ここにする」`;
      $("pickBar").hidden = false;
      $("pickCross").hidden = false;
      map.getContainer().style.cursor = "crosshair";
      if (pickMark) pickMark.remove();
      pickMark = p.lat === null ? null : L.circleMarker([p.lat, p.lon], { radius: 10, color: "#e65100", weight: 3, fill: false, dashArray: "3 3", interactive: false })
        .bindTooltip("今の位置", { permanent: true, direction: "right", offset: [10, 0] }).addTo(map);
      if (p.lat !== null) map.setView([p.lat, p.lon], 17);
    }
  }));

  $("panel").addEventListener("change", run(async e => {
    const field = e.target.dataset.field;
    if (field) {
      const id = Number(e.target.closest("[data-person]").dataset.person);
      const value = field === "roster_obtained" ? e.target.value === "1" : e.target.value;
      e.target.disabled = true;
      try { await updatePerson(id, { [field]: value }); } finally { render(); }
      return;
    }
    if (e.target.id === "minutes") {
      minutes = Math.max(0, Number(e.target.value) || 0);
      localStorage.setItem("visit_minutes", minutes);
      render();
    }
    if (e.target.id === "perCourse") perCourse = Number(e.target.value) || perCourse;
    if (e.target.id === "onlyUnvisited") onlyUnvisited = e.target.checked;
  }));

  $("listSelect").onchange = run(e => openList(Number(e.target.value)));
  $("uploadBtn").onclick = () => $("csvFile").click();
  $("csvFile").onchange = run(async () => {
    const file = $("csvFile").files[0];
    $("csvFile").value = "";
    if (!file) return;
    const body = new FormData();
    body.append("file", file);
    $("uploadBtn").disabled = true;
    toast("名簿を読み込んで、学区に分けています…", 60000);
    try {
      const { id } = await api("/api/visit/lists", { method: "POST", body });
      await loadLists(id);
      toast(`${people.size}人を${districtNames().filter(Boolean).length}の小学校区に分けました`);
    } finally { $("uploadBtn").disabled = false; }
  });
  $("deleteBtn").onclick = run(async () => {
    if (!confirm(`「${list.name}」を削除します。訪問の記録とルートも消え、元に戻せません。よろしいですか？`)) return;
    await api(`/api/visit/lists/${list.id}`, { method: "DELETE" });
    await loadLists();
    toast("名簿を削除しました");
  });

  loadBorders().catch(e => toast(e.message));
  loadLists().catch(e => { $("panel").innerHTML = `<p class="warn">${esc(e.message)}</p>`; });
})();
