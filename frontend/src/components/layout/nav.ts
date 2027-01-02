import type { ParseKeys } from "i18next";

/** Only navigation keys: keeps ``t(label)`` cheap to type-check. */
type NavKey = Extract<ParseKeys, `nav.${string}`>;
import {
  AlertCircle,
  Clock,
  FileText,
  FolderTree,
  Heart,
  Image,
  LayoutDashboard,
  MessageCircle,
  Search,
  Settings,
  Share2,
  TestTube,
  Users,
  type LucideIcon,
} from "lucide-react";

export interface NavItem {
  path: string;
  label: NavKey;
  icon: LucideIcon;
}

/** Primary navigation, shared by the desktop SideNav and the mobile
 *  NavDrawer so the two can never drift. */
export const NAV_ITEMS: NavItem[] = [
  { path: "/", label: "nav.dashboard", icon: LayoutDashboard },
  { path: "/patients", label: "nav.patients", icon: Users },
  { path: "/documents", label: "nav.documents", icon: FileText },
  { path: "/timeline", label: "nav.timeline", icon: Clock },
  { path: "/events", label: "nav.events", icon: Heart },
  { path: "/unclassified", label: "nav.unclassified", icon: AlertCircle },
  { path: "/lab-results", label: "nav.labResults", icon: TestTube },
  { path: "/imaging", label: "nav.imaging", icon: Image },
  { path: "/chat", label: "nav.chat", icon: MessageCircle },
  { path: "/search", label: "nav.search", icon: Search },
  { path: "/shares", label: "nav.shares", icon: Share2 },
];

/** Secondary destinations that live outside the main list. */
export const SECONDARY_NAV_ITEMS: NavItem[] = [
  { path: "/settings", label: "nav.settings", icon: Settings },
  { path: "/files", label: "nav.files", icon: FolderTree },
];

// Titles for every top-level route, including the ones that were moved
// out of the main nav but still exist as pages (Settings, Files).
const PAGE_TITLES: Record<string, NavKey> = {
  "/": "nav.dashboard",
  "/patients": "nav.patients",
  "/documents": "nav.documents",
  "/timeline": "nav.timeline",
  "/events": "nav.events",
  "/unclassified": "nav.unclassified",
  "/lab-results": "nav.labResults",
  "/imaging": "nav.imaging",
  "/chat": "nav.chat",
  "/search": "nav.search",
  "/shares": "nav.shares",
  "/settings": "nav.settings",
  "/files": "nav.files",
};

export function pageTitleFor(pathname: string): NavKey | null {
  if (pathname === "/") return PAGE_TITLES["/"];
  // Longest-prefix match so /settings/analysis/providers still reads
  // "Settings" rather than falling through.
  const sorted = Object.keys(PAGE_TITLES)
    .filter((p) => p !== "/")
    .sort((a, b) => b.length - a.length);
  const match = sorted.find(
    (p) => pathname === p || pathname.startsWith(p + "/"),
  );
  return match ? PAGE_TITLES[match] : null;
}

export function isNavItemActive(path: string, pathname: string): boolean {
  return path === "/" ? pathname === "/" : pathname.startsWith(path);
}
