"use client";

import { useEffect, useState } from "react";
import { useRouter } from "next/navigation";
import { createClient } from "@/lib/supabase/client";

export default function LoginPage() {
  const router = useRouter();
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [sent, setSent] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);

  // The magic-link callback bounces back here with ?error=auth when the link
  // is expired or was opened on another device.
  useEffect(() => {
    if (new URLSearchParams(window.location.search).get("error") === "auth") {
      setError("That sign-in link didn't work (expired or opened on another device). Try again.");
    }
  }, []);

  const usePassword = password.length > 0;

  async function submit(e: React.FormEvent) {
    e.preventDefault();
    setLoading(true);
    setError(null);
    const supabase = createClient();

    if (usePassword) {
      const { error } = await supabase.auth.signInWithPassword({ email, password });
      if (error) {
        setLoading(false);
        setError(
          error.code === "invalid_credentials"
            ? "Wrong email or password. No password yet? Leave it empty to get a magic link, then set one under Account."
            : error.message,
        );
        return;
      }
      router.push("/");
      router.refresh();
      return;
    }

    const { error } = await supabase.auth.signInWithOtp({
      email,
      options: { emailRedirectTo: `${window.location.origin}/auth/callback` },
    });
    setLoading(false);
    if (error) setError(error.message);
    else setSent(true);
  }

  return (
    <div className="login-card panel">
      <h2>Crawler LLP — sign in</h2>
      {sent ? (
        <p>
          Check <strong>{email}</strong> for a magic link. Open it on this
          device to sign in.
        </p>
      ) : (
        <form onSubmit={submit} className="row" style={{ flexDirection: "column", alignItems: "stretch" }}>
          <input
            type="email"
            required
            autoComplete="email"
            placeholder="you@example.com"
            value={email}
            onChange={(e) => setEmail(e.target.value)}
          />
          <input
            type="password"
            autoComplete="current-password"
            placeholder="Password (optional)"
            value={password}
            onChange={(e) => setPassword(e.target.value)}
          />
          <button className="btn" disabled={loading} type="submit">
            {usePassword
              ? loading ? "Signing in…" : "Sign in"
              : loading ? "Sending…" : "Send magic link"}
          </button>
          {error && <p className="tag-red" style={{ margin: 0 }}>{error}</p>}
          <p className="muted" style={{ fontSize: 13, margin: 0 }}>
            Leave the password empty to get a magic link by email. You can set
            a password from the Account page once signed in.
          </p>
          <p className="muted" style={{ fontSize: 13, margin: 0 }}>
            Access is restricted to approved accounts.
          </p>
        </form>
      )}
    </div>
  );
}
