import "./globals.css";
import type { Metadata } from "next";
import Link from "next/link";
import { createClient } from "@/lib/supabase/server";
import SignOut from "@/components/SignOut";
import Nav from "@/components/Nav";

export const metadata: Metadata = {
  title: "Crawler LLP",
  description: "Liga Portugal stats — monitor & trigger crawls",
};

export default async function RootLayout({
  children,
}: {
  children: React.ReactNode;
}) {
  const supabase = createClient();
  const {
    data: { user },
  } = await supabase.auth.getUser();

  return (
    <html lang="en">
      <body>
        {user && (
          <header className="site">
            <div className="inner">
              <Link href="/" className="brand">⚽ Crawler LLP</Link>
              <Nav />
              <span className="spacer" />
              <Link href="/account" className="muted" style={{ fontSize: 13 }} title="Account and password">
                {user.email}
              </Link>
              <SignOut />
            </div>
          </header>
        )}
        <main className="container">{children}</main>
      </body>
    </html>
  );
}
