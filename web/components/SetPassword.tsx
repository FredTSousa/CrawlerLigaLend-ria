"use client";

import { useState } from "react";
import { createClient } from "@/lib/supabase/client";

const MIN_LENGTH = 8;

// Lets a signed-in user (usually one who came in by magic link) set or change
// a password, so next time they can sign in with email + password instead.
export default function SetPassword() {
  const [password, setPassword] = useState("");
  const [confirm, setConfirm] = useState("");
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [saved, setSaved] = useState(false);

  async function submit(e: React.FormEvent) {
    e.preventDefault();
    setError(null);
    setSaved(false);
    if (password.length < MIN_LENGTH) {
      setError(`Use at least ${MIN_LENGTH} characters.`);
      return;
    }
    if (password !== confirm) {
      setError("The two passwords don't match.");
      return;
    }
    setLoading(true);
    const { error } = await createClient().auth.updateUser({ password });
    setLoading(false);
    if (error) {
      if (error.code === "reauthentication_needed") {
        setError("For security, sign out and sign back in with a magic link, then set the password right away.");
      } else if (error.code === "same_password") {
        setError("That's already your password.");
      } else {
        setError(error.message);
      }
      return;
    }
    setPassword("");
    setConfirm("");
    setSaved(true);
  }

  return (
    <form onSubmit={submit} className="row" style={{ flexDirection: "column", alignItems: "stretch", maxWidth: 360 }}>
      <input
        type="password"
        autoComplete="new-password"
        placeholder="New password"
        value={password}
        onChange={(e) => setPassword(e.target.value)}
      />
      <input
        type="password"
        autoComplete="new-password"
        placeholder="Repeat new password"
        value={confirm}
        onChange={(e) => setConfirm(e.target.value)}
      />
      <button className="btn" disabled={loading || !password} type="submit">
        {loading ? "Saving…" : "Save password"}
      </button>
      {error && <p className="tag-red" style={{ margin: 0 }}>{error}</p>}
      {saved && (
        <p className="tag-green" style={{ margin: 0 }}>
          Password saved. You can now sign in with your email and this password.
        </p>
      )}
    </form>
  );
}
