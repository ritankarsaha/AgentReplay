import { Skeleton } from "@/components/ui/skeleton";

export default function CompareRunsLoading() {
  return (
    <main className="mx-auto flex w-full max-w-6xl flex-1 flex-col gap-4 px-6 py-10">
      <Skeleton className="h-4 w-16" />
      <Skeleton className="h-12 w-72" />
      <Skeleton className="h-24 w-full" />
      <div className="grid grid-cols-1 gap-3 md:grid-cols-2">
        <Skeleton className="h-28 w-full" />
        <Skeleton className="h-28 w-full" />
      </div>
      <Skeleton className="h-64 w-full" />
    </main>
  );
}
