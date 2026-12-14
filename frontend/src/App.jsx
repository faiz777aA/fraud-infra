import { useCallback, useEffect, useRef, useState } from "react";

const KEY = "reveal_order_id";

async function api(path, opts) {
  const r = await fetch(`/api${path}`, opts);
  const data = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(data.detail || "Something went wrong");
  return data;
}

// seconds remaining until a deadline (ms epoch); the deadline is built from the
// server's "seconds_left", so a wrong device clock cannot extend the window.
function useCountdown(deadline) {
  const [now, setNow] = useState(Date.now());
  useEffect(() => {
    if (!deadline) return;
    const t = setInterval(() => setNow(Date.now()), 500);
    return () => clearInterval(t);
  }, [deadline]);
  return deadline ? Math.max(0, Math.ceil((deadline - now) / 1000)) : null;
}

const mmss = (s) => `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
const inr = (n) => n.toLocaleString("en-IN");

export default function App() {
  const [phase, setPhase] = useState("loading"); // loading | form | paying | revealed | expired
  const [amount, setAmount] = useState(1);
  const [order, setOrder] = useState(null);      // { id, qr_image, amount }
  const [total, setTotal] = useState(null);
  const [deadline, setDeadline] = useState(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const left = useCountdown(deadline);
  const polling = useRef(false);

  const reset = useCallback((next) => {
    localStorage.removeItem(KEY);
    setOrder(null); setTotal(null); setDeadline(null);
    setPhase(next);
  }, []);

  // Ask the server where this order stands and move the UI accordingly.
  const check = useCallback(async (id) => {
    if (polling.current) return;
    polling.current = true;
    try {
      const s = await api(`/orders/${id}/status`);
      if (s.status === "paid") {
        const t = await api(`/total?token=${encodeURIComponent(s.token)}`);
        setTotal(t.total_rupees);
        setDeadline(Date.now() + t.seconds_left * 1000);
        setPhase("revealed");
      } else if (s.status === "created") {
        setOrder({ id, qr_image: s.qr_image, amount: s.amount });
        setDeadline(Date.now() + s.seconds_left * 1000);
        setPhase("paying");
      } else {
        reset("expired");
      }
    } catch {
      reset("form"); // unknown order id etc.
    } finally {
      polling.current = false;
    }
  }, [reset]);

  // On first load: resume an order that survived a refresh.
  useEffect(() => {
    const saved = localStorage.getItem(KEY);
    if (saved) check(saved);
    else setPhase("form");
  }, [check]);

  // While waiting for payment, poll every 2.5s.
  useEffect(() => {
    if (phase !== "paying" || !order) return;
    const t = setInterval(() => check(order.id), 2500);
    return () => clearInterval(t);
  }, [phase, order, check]);

  // Timers hit zero: server is the authority, so re-check / close the view.
  useEffect(() => {
    if (left !== 0) return;
    if (phase === "paying" && order) check(order.id);
    if (phase === "revealed") reset("expired");
  }, [left, phase, order, check, reset]);

  const start = async () => {
    setError(""); setBusy(true);
    try {
      const { order_id } = await api("/orders", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ amount: Number(amount) }),
      });
      localStorage.setItem(KEY, order_id);
      await check(order_id);
    } catch (e) {
      setError(e.message);
    } finally {
      setBusy(false);
    }
  };

  if (phase === "loading") return <div className="card"><p className="muted">Loading…</p></div>;

  if (phase === "revealed")
    return (
      <div className="card">
        <h2>Total received so far</h2>
        <div className="big">₹{inr(total)}</div>
        <p className="muted">This view closes in {mmss(left ?? 0)}. Pay again to see it later.</p>
      </div>
    );

  if (phase === "paying")
    return (
      <div className="card">
        <h2>Scan to pay ₹{inr(order.amount)}</h2>
        <img className="qr" src={order.qr_image} alt="UPI QR code" />
        <p className="muted">Waiting for payment… QR valid for {mmss(left ?? 0)}</p>
        <button onClick={() => reset("form")}>Cancel</button>
      </div>
    );

  return (
    <div className="card">
      <h2>Pay to reveal the total</h2>
      <p className="muted">Choose any amount from ₹1 to ₹1,00,000. Your payment is added to the total.</p>
      {phase === "expired" && <p className="err">Your session ended. Pay again to view the total.</p>}
      <input type="number" min="1" max="100000" step="1" value={amount}
             onChange={(e) => setAmount(e.target.value)} />
      <button onClick={start} disabled={busy || !(amount >= 1 && amount <= 100000)}>
        {busy ? "Please wait…" : `Pay ₹${amount || 0}`}
      </button>
      {error && <p className="err">{error}</p>}
    </div>
  );
}
