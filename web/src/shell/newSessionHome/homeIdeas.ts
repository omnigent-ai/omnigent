import {
  BarChart3,
  BriefcaseBusiness,
  Bug,
  CalendarDays,
  ClipboardList,
  Code2,
  FileCheck2,
  FileText,
  GitPullRequest,
  Mail,
  MessageSquare,
  PackageCheck,
  Palette,
  Search,
  ShieldCheck,
  ShoppingBag,
  Target,
  TestTube2,
  Users,
  type LucideIcon,
} from "lucide-react";

export interface HomeIdea {
  title: string;
  description: string;
  icon: LucideIcon;
  placement?: string;
  emphasized?: boolean;
}

export const HOME_IDEA_SECTIONS: {
  id: string;
  title: string;
  rows: string;
  columns: string;
  cards: HomeIdea[];
}[] = [
  {
    id: "engineering",
    title: "Engineering",
    rows: "@min-[680px]:auto-rows-[minmax(176px,auto)]",
    cards: [
      {
        title: "Build a feature",
        description:
          "Turn an idea into working code, from the first plan to a feature ready to ship.",
        icon: Code2,
        placement: "@min-[680px]:col-span-2 @min-[680px]:row-span-2",
        emphasized: true,
      },
      {
        title: "Explore codebase",
        description: "Find your way around a repo and understand how the pieces fit together.",
        icon: Search,
      },
      {
        title: "Fix a bug",
        description: "Find the root cause and work through a focused fix.",
        icon: Bug,
      },
      {
        title: "Review changes",
        description: "Catch bugs, spot risks, and simplify your latest changes.",
        icon: GitPullRequest,
      },
      {
        title: "Add test coverage",
        description: "Cover the important paths and keep regressions out.",
        icon: TestTube2,
      },
    ],
    columns: "@min-[680px]:grid-cols-4",
  },
  {
    id: "research",
    title: "Research",
    rows: "@min-[680px]:auto-rows-[minmax(164px,auto)]",
    columns: "@min-[680px]:grid-cols-3",
    cards: [
      {
        title: "Research & pitch",
        description: "Find the right opportunities and turn the research into a compelling pitch.",
        icon: Target,
        placement: "@min-[680px]:row-span-2",
        emphasized: true,
      },
      {
        title: "Compare competitors",
        description: "Map capabilities, tradeoffs, and opportunities in your market.",
        icon: BarChart3,
      },
      {
        title: "Review a contract",
        description: "Spot risky terms and prepare the right questions before signing.",
        icon: ShieldCheck,
      },
      {
        title: "Turn research into a brief",
        description:
          "Bring scattered sources together into a clear recommendation your team can act on.",
        icon: FileText,
        placement: "@min-[680px]:col-span-2",
      },
    ],
  },
  {
    id: "design",
    title: "Design",
    rows: "@min-[680px]:auto-rows-[minmax(154px,auto)]",
    columns: "@min-[680px]:grid-cols-3",
    cards: [
      {
        title: "Fix a confusing flow",
        description:
          "Find where users get stuck and design clearer steps, decisions, and feedback.",
        icon: Palette,
        placement: "@min-[680px]:row-span-2",
      },
      {
        title: "Improve onboarding",
        description: "Help new users reach their first useful outcome with fewer steps.",
        icon: ClipboardList,
      },
      {
        title: "Audit accessibility",
        description: "Find contrast, navigation, and interaction issues that get in the way.",
        icon: Search,
      },
      {
        title: "Simplify a dense screen",
        description:
          "Make a complex dashboard or settings page easier to scan and use with a clearer layout and hierarchy.",
        icon: Target,
        placement: "@min-[680px]:col-span-2 @min-[680px]:row-span-2",
        emphasized: true,
      },
      {
        title: "Design better empty states",
        description:
          "Give users useful context and a clear next step when there is nothing to show.",
        icon: FileCheck2,
      },
    ],
  },
  {
    id: "daily-work",
    title: "Productivity",
    rows: "@min-[680px]:auto-rows-[minmax(152px,auto)]",
    columns: "@min-[680px]:grid-cols-3",
    cards: [
      {
        title: "Tame your inbox",
        description: "Surface what matters and draft thoughtful replies.",
        icon: Mail,
      },
      {
        title: "Plan a project",
        description: "Break a goal into clear steps, milestones, and a practical path forward.",
        icon: ClipboardList,
        placement: "@min-[680px]:col-start-1 @min-[680px]:row-start-1 @min-[680px]:row-span-3",
        emphasized: true,
      },
      {
        title: "Meet your Chief of Staff",
        description:
          "Keep your inbox, calendar, and follow-ups moving while you focus on the bigger picture.",
        icon: BriefcaseBusiness,
        placement: "@min-[680px]:col-start-3 @min-[680px]:row-start-1 @min-[680px]:row-span-3",
      },
      {
        title: "Prepare for meetings",
        description: "Bring the agenda, context, and open questions together.",
        icon: CalendarDays,
        placement: "@min-[680px]:col-start-2 @min-[680px]:row-start-2",
      },
      {
        title: "Write a project update",
        description: "Share progress, blockers, and what happens next.",
        icon: FileText,
        placement: "@min-[680px]:col-start-2 @min-[680px]:row-start-3",
      },
    ],
  },
  {
    id: "operations",
    title: "Operations",
    rows: "@min-[680px]:auto-rows-[minmax(164px,auto)]",
    columns: "@min-[680px]:grid-cols-3",
    cards: [
      {
        title: "Keep customers moving",
        description:
          "Triage the support queue, draft useful answers, and make sure every follow-up lands.",
        icon: MessageSquare,
        placement: "@min-[680px]:col-span-2",
        emphasized: true,
      },
      {
        title: "Find your next hire",
        description:
          "Source promising candidates, prepare outreach, and keep the hiring process organized.",
        icon: Users,
        placement: "@min-[680px]:row-span-2",
      },
      {
        title: "Get ready to release",
        description: "Check open changes and put together a release checklist.",
        icon: PackageCheck,
      },
      {
        title: "Source the right products",
        description: "Compare suppliers, quotes, and inventory in one place.",
        icon: ShoppingBag,
      },
    ],
  },
  {
    id: "improvement",
    title: "Improvement",
    rows: "@min-[680px]:auto-rows-[minmax(164px,auto)]",
    columns: "@min-[680px]:grid-cols-3",
    cards: [
      {
        title: "Refresh your content",
        description: "Update older posts and track their impact on search.",
        icon: FileText,
      },
      {
        title: "Run a release review",
        description:
          "Pull together test results, open issues, and recent changes so your team can ship with confidence.",
        icon: FileCheck2,
        placement: "@min-[680px]:col-span-2",
        emphasized: true,
      },
    ],
  },
];
