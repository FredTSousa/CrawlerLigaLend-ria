import { createClient } from "@/lib/supabase/server";
import SetPassword from "@/components/SetPassword";

export const dynamic = "force-dynamic";

export default async function AccountPage() {
  const supabase = createClient();
  const {
    data: { user },
  } = await supabase.auth.getUser();

  return (
    <div className="panel">
      <h2 style={{ margin: 0 }}>Account</h2>
      <p className="muted" style={{ fontSize: 13, marginTop: 8 }}>
        Signed in as <b>{user?.email}</b>. Setting a password is optional: once
        set, you can sign in with email + password instead of waiting for a
        magic link. The magic link keeps working either way, so it doubles as
        &ldquo;forgot password&rdquo;: sign in with a link and set a new one here.
      </p>
      <SetPassword />
    </div>
  );
}
