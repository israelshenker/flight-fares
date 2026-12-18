// Shared rental searches: a read-only page (rental-trip.html#<token>) for friends and family.
// Used by rental.html (owner's page), rental-trip.html (the shared page) and the price-check
// relay (run in Node). Same scheme as shared flight trips: the token in the link gives the file
// id and the AES-GCM key (SHA-256 of "id:"+token and "key:"+token). The file docs/r/<id>.json
// holds only that search's prices, locked with the key; the key is never sent to a server.
(function (root) {
  const enc = new TextEncoder();
  const b64 = b => { let t = ""; for (const x of new Uint8Array(b)) t += String.fromCharCode(x); return btoa(t); };
  const unb64 = s => Uint8Array.from(atob(s), c => c.charCodeAt(0));
  const b64url = b => b64(b).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
  const unb64url = s => unb64(s.replace(/-/g, "+").replace(/_/g, "/") + "===".slice((s.length + 3) % 4));
  const sha = async x => new Uint8Array(await crypto.subtle.digest("SHA-256", enc.encode(x)));

  async function rentalIds(token) {
    const id = [...(await sha("id:" + token)).slice(0, 12)].map(b => b.toString(16).padStart(2, "0")).join("");
    return {id, key: b64url(await sha("key:" + token))};
  }
  async function rentalNewToken() { return b64url(crypto.getRandomValues(new Uint8Array(12))); }

  // The car types each search follows, same as rental.html's series().
  function rentalSeries(t) {
    const out = [{k: "Cheapest", type: null}, {k: "Intermediate SUV", type: "Intermediate SUV"}, {k: "Minivan", type: "Mini Van"}, {k: "Premium SUV", type: "Premium SUV"}];
    if (t.custom_type && !["Intermediate SUV", "Mini Van", "Premium SUV"].includes(t.custom_type)) out.push({k: t.custom_type, type: t.custom_type});
    return out;
  }
  const low = (c, type) => (c?.prices || []).filter(r => !type || r.type === type).sort((a, b) => a.p - b.p)[0] || null;

  // What the shared page shows: the search, its flight, the lowest price per car type at each
  // check (last 60 checks) and every price from the newest check. No alerts, no settings.
  // One check per day (Eastern time): the latest check of each day, oldest first.
  function rentalDaily(checks) {
    const day = c => new Date(c.checked).toLocaleDateString("en-CA", {timeZone: "America/New_York"}), by = new Map();
    for (const c of (checks || []).slice().sort((a, b) => a.checked < b.checked ? -1 : 1)) by.set(day(c), c);
    return [...by.values()];
  }
  function rentalSnap(t, checks) {
    const cs = rentalDaily(checks);
    const ser = rentalSeries(t), last = cs[cs.length - 1];
    return {
      v: 1,
      search: {location: t.location, dropoff_location: t.dropoff_location || "", pickup_date: t.pickup_date, pickup_time: t.pickup_time,
        dropoff_date: t.dropoff_date, dropoff_time: t.dropoff_time, flight: t.flight || "", custom_type: t.custom_type || ""},
      series: ser.map(s => s.k),
      history: cs.slice(-60).map(c => ({checked: c.checked, low: ser.map(s => { const r = low(c, s.type); return r ? {p: r.p, co: r.co, branch: r.branch || "", type: r.type} : null; })})),
      last: last ? {checked: last.checked, prices: (last.prices || []).map(r => ({type: r.type, co: r.co, branch: r.branch || "", p: r.p}))} : null,
    };
  }

  async function rentalSeal(snap, key) {
    const k = await crypto.subtle.importKey("raw", unb64url(key), "AES-GCM", false, ["encrypt"]);
    const iv = crypto.getRandomValues(new Uint8Array(12));
    const data = await crypto.subtle.encrypt({name: "AES-GCM", iv}, k, enc.encode(JSON.stringify(snap)));
    return {v: 1, iv: b64(iv), data: b64(data)};
  }
  async function rentalOpen(box, key) {
    const k = await crypto.subtle.importKey("raw", unb64url(key), "AES-GCM", false, ["decrypt"]);
    const data = await crypto.subtle.decrypt({name: "AES-GCM", iv: unb64(box.iv)}, k, unb64(box.data));
    return JSON.parse(new TextDecoder().decode(data));
  }

  Object.assign(root, {rentalIds, rentalNewToken, rentalDaily, rentalSnap, rentalSeal, rentalOpen, rentalSeries});
})(typeof window !== "undefined" ? window : globalThis);
