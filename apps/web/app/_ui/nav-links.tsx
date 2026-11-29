"use client";

import Link from "next/link";
import { usePathname } from "next/navigation";

import { GitHubIcon } from "./icons";
import styles from "../layout.module.css";

interface NavItem {
  href: string;
  label: string;
}

export function NavLinks({ live }: { live: boolean }) {
  const pathname = usePathname();
  const items: NavItem[] = [
    { href: "/live", label: "Live demo" },
    { href: "/watch", label: "Case library" },
    { href: "/results", label: "Performance" },
    ...(live
      ? [
          { href: "/queue", label: "Queue" },
          { href: "/evals", label: "Evals" },
          { href: "/lessons", label: "Lessons" },
        ]
      : []),
    { href: "/about", label: "Methodology" },
  ];

  return (
    <nav aria-label="Main" className={styles.nav}>
      {items.map((item) => {
        const active = pathname === item.href || pathname.startsWith(`${item.href}/`);
        return (
          <Link
            key={item.href}
            href={item.href}
            className={`${styles.navLink}${active ? ` ${styles.navActive}` : ""}`}
            aria-current={active ? "page" : undefined}
          >
            {item.label}
          </Link>
        );
      })}
      <a
        href="https://github.com/sachinsingh018/bank-agent-harness"
        className={styles.navIcon}
        aria-label="Source code on GitHub"
        title="Source code on GitHub"
        rel="noopener noreferrer"
      >
        <GitHubIcon size={18} />
      </a>
    </nav>
  );
}
