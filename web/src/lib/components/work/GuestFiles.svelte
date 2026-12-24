<script lang="ts">
  import Skeleton from "$lib/components/kit/Skeleton.svelte";
  import Download from "@lucide/svelte/icons/download";
  import Trash2 from "@lucide/svelte/icons/trash-2";
  import { onMount } from "svelte";
  import { getJSON, send } from "$lib/api";
  import StatusNote from "$lib/components/StatusNote.svelte";
  import IconButton from "$lib/components/kit/IconButton.svelte";
  import { Button } from "$lib/components/ui/button";
  import * as Card from "$lib/components/ui/card";
  import Confirm from "$lib/components/work/Confirm.svelte";
  import { toast } from "$lib/toast.svelte";

  // GET /api/guest-files/list, /raw; POST /delete (dom/web/api_guest_files.py). Its own folder, never the workspace.
  type Shot = { name: string; size: number };
  type Task = { token: string; task: string | null; chat: string | null; asker: string | null; brief: string | null; status: string | null; when: string; files: Shot[] };
  type Listing = { keep_days: number; bytes: number; tasks: Task[] };

  let listing = $state<Listing | null>(null);
  let failed = $state("");
  let busy = $state(false);
  let deleting = $state<{ token: string; task: string | null; name: string | null } | null>(null);

  // A download link ends in the file's own name: a phone's browser asks about the file by the link's last part.
  const raw = (token: string, name: string, download = false) =>
    `/api/guest-files/raw${download ? `/${encodeURIComponent(name)}` : ""}?token=${token}&name=${encodeURIComponent(name)}${download ? "&download=true" : ""}`;
  const size = (bytes: number) => (bytes < 1000 ? `${bytes} B` : bytes < 1_000_000 ? `${Math.round(bytes / 1000)} KB` : `${(bytes / 1_000_000).toFixed(1)} MB`);
  const when = (iso: string) => new Date(iso).toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" });
  const count = (tasks: Task[]) => tasks.reduce((sum, item) => sum + item.files.length, 0);
  // "1-front_page.png" is shown as "front page": the number only keeps names apart.
  const shown = (name: string) => name.replace(/^\d+-/, "").replace(/\.png$/, "").replace(/[_-]+/g, " ");

  async function load() {
    try {
      listing = await getJSON<Listing>("/api/guest-files/list");
      failed = "";
    } catch (error) {
      failed = error instanceof Error ? error.message : "Unknown error";
    }
  }

  // What the owner calls a task: its number, or a plain word when its row is gone and only the pictures are left.
  const called = (task: string | null) => (task === null ? "a task no longer listed" : `task ${task}`);

  async function remove(token: string, name: string | null) {
    busy = true;
    try {
      const done = await send<{ message: string }>("/api/guest-files/delete", name === null ? { token } : { token, name });
      toast.show("ok", done.message);
    } catch {
      // send() already showed why
    } finally {
      busy = false;
    }
    await load();
  }

  onMount(load);
</script>

{#if listing === null && failed}
  <StatusNote tone="error" title="Couldn't load the guest screenshots" detail={`Dom's dashboard answered: ${failed}.`}>
    <Button variant="outline" onclick={load}>Try again</Button>
  </StatusNote>
{:else if listing === null}
  <Skeleton shape="rows" count={3} />
{:else if listing.tasks.length === 0}
  <StatusNote
    title="No guest screenshots yet"
    detail={listing.keep_days > 0
      ? `When a desktop task for a group or a friend sends a screenshot to its chat, a copy is kept here for ${listing.keep_days} days. Nothing else such a task makes is kept, and none of it is in the workspace.`
      : "Keeping the screenshots of guest desktop tasks is switched off ([desktop.guest] keep_artifacts_days is 0)."}
  />
{:else}
  <p class="mb-3 text-sm text-muted-foreground" role="status">
    {count(listing.tasks)} screenshot{count(listing.tasks) === 1 ? "" : "s"} from {listing.tasks.length} task{listing.tasks.length === 1 ? "" : "s"}, {size(listing.bytes)}.
    {listing.keep_days > 0 ? `Removed after ${listing.keep_days} days.` : "New ones are not kept."}
  </p>
  <ul class="grid gap-3" aria-label="Guest desktop tasks with screenshots">
    {#each listing.tasks as item (item.token)}
      <li>
        <Card.Root>
          <Card.Header class="gap-1">
            <div class="flex items-start gap-3">
              <div class="min-w-0 flex-1">
                <Card.Title class="truncate text-base">{item.chat ?? "A chat"}</Card.Title>
                <Card.Description>
                  {#if item.task !== null && item.status}<a href={`/app/work?task=${item.task}`} class="font-medium text-signal-strong underline underline-offset-2">Task #{item.task}</a>{:else if item.task !== null}Task #{item.task} (no longer listed){:else}Task no longer listed{/if}
                  {#if item.asker} · asked by {item.asker}{/if} · {when(item.when)}
                </Card.Description>
              </div>
              <IconButton
                label={`Delete all screenshots of ${called(item.task)}`}
                icon={Trash2}
                variant="destructive"
                disabled={busy}
                onclick={() => (deleting = { token: item.token, task: item.task, name: null })}
              />
            </div>
            {#if item.brief}<p class="line-clamp-2 text-sm text-muted-foreground">{item.brief}</p>{/if}
          </Card.Header>
          <Card.Content>
            <ul class="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-3" aria-label={`Screenshots of ${called(item.task)}`}>
              {#each item.files as file (file.name)}
                <li class="flex flex-col gap-2">
                  <a href={raw(item.token, file.name)} target="_blank" rel="noopener" class="block overflow-hidden rounded-lg border bg-raised focus-visible:ring-3" aria-label={`Open ${shown(file.name)} in a new tab`}>
                    <img src={raw(item.token, file.name)} alt={`Screenshot ${shown(file.name)}`} loading="lazy" class="aspect-video w-full object-cover object-top" />
                  </a>
                  <div class="flex items-center gap-2">
                    <span class="min-w-0 flex-1">
                      <span class="block truncate text-sm font-medium">{shown(file.name)}</span>
                      <span class="block text-meta text-muted-foreground">{size(file.size)}</span>
                    </span>
                    <IconButton label={`Download ${shown(file.name)}`} icon={Download} variant="outline" href={raw(item.token, file.name, true)} download={file.name} />
                    <IconButton label={`Delete ${shown(file.name)}`} icon={Trash2} variant="destructive" disabled={busy} onclick={() => (deleting = { token: item.token, task: item.task, name: file.name })} />
                  </div>
                </li>
              {/each}
            </ul>
          </Card.Content>
        </Card.Root>
      </li>
    {/each}
  </ul>
{/if}

<Confirm
  bind:open={() => deleting !== null, (open) => !open && (deleting = null)}
  title={deleting?.name ? `Delete ${shown(deleting.name)}?` : `Delete the screenshots of ${called(deleting?.task ?? null)}?`}
  description="It is removed from this view for good. The chat keeps the copy it was sent in Telegram, and the task itself stays on the Tasks page."
  keep="Keep it"
  action="Delete"
  onconfirm={() => deleting && remove(deleting.token, deleting.name)}
/>
