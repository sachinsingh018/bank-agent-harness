import type { Metadata } from "next";
import { Archivo, IBM_Plex_Mono, IBM_Plex_Sans } from "next/font/google";
import Link from "next/link";
import type { ReactNode } from "react";

import { webDecisionsEnabled } from "../lib/flags";
import { pageMeta, SITE_DESCRIPTION, SITE_NAME, siteUrl } from "../lib/meta";
import { isBundleMode } from "../lib/source";
import { NavLinks } from "./_ui/nav-links";
import "./globals.css";
import styles from "./layout.module.css";

// Variable width Archivo for architectural display headings and large verdict figures.
const archivo = Archivo({
  subsets: ["latin"],
  axes: ["wdth"],
  variable: "--font-archivo",
  display: "swap",
});

// Institutional sans for UI chrome, tables and analytical prose.
const plexSans = IBM_Plex_Sans({
  subsets: ["latin"],
  weight: ["400", "500", "600", "700"],
  variable: "--font-sans",
  display: "swap",
});

// Technical monospace for alert IDs, account numbers, code paths and trace telemetry.
const plexMono = IBM_Plex_Mono({
  subsets: ["latin"],
  weight: ["400", "500", "600"],
  variable: "--font-mono",
  display: "swap",
});

export const metadata: Metadata = {
  ...pageMeta(SITE_NAME, SITE_DESCRIPTION),
  metadataBase: siteUrl(),
};

function DeskEmblem() {
  return (
    <svg
      className={styles.emblem}
      viewBox="0 0 24 24"
      width="20"
      height="20"
      aria-hidden="true"
      fill="none"
    >
      <rect x="2.5" y="2.5" width="19" height="19" rx="4" stroke="currentColor" strokeWidth="1.75" />
      <circle cx="8" cy="12" r="2.2" fill="currentColor" />
      <circle cx="16.5" cy="7.5" r="1.75" stroke="currentColor" strokeWidth="1.5" />
      <circle cx="16.5" cy="16.5" r="1.75" stroke="currentColor" strokeWidth="1.5" />
      <path d="M10.1 11.1L14.7 8.4M10.1 12.9L14.7 15.6" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" />
    </svg>
  );
}

export default function RootLayout({ children }: { children: ReactNode }) {
  // The public site (bundle mode) links only to pages that work without the API.
  const live = !isBundleMode();
  return (
    <html
      lang="en"
      className={`${archivo.variable} ${plexSans.variable} ${plexMono.variable}`}
    >
      <body>
        <a href="#content" className="skip-link">
          Skip to content
        </a>
        <header className="site-header">
          <div className="bar">
            <Link href="/" className={`brand ${styles.brandLink}`}>
              <DeskEmblem />
              <span>AML Alert Desk</span>
            </Link>
            <NavLinks live={live} />
          </div>
          {!webDecisionsEnabled() && (
            <div className="replay-banner" role="status">
              <p>
                <span className={styles.statusDot} aria-hidden="true" />
                <span>
                  Replay mode: you can browse recorded cases, checks and evaluation results.
                  Decisions are disabled, so nothing here changes any data.
                </span>
              </p>
            </div>
          )}
        </header>
        <main id="content">{children}</main>
      </body>
    </html>
  );
}
