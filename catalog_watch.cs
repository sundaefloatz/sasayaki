using System;
using System.Collections.Generic;
using System.IO;
using System.Threading;
using System.Threading.Tasks;

// Watcher registration may walk thousands of bind-mounted directories on Linux.
// Do it off the request thread; publish a generation when registration completes
// so a snapshot built during that window is rebuilt once coverage is established.
public sealed class SasayakiCatalogWatch : IDisposable {
    readonly List<FileSystemWatcher> watchers = new List<FileSystemWatcher>();
    readonly object gate = new object();
    long revision;
    bool disposed;
    public long Revision { get { return Interlocked.Read(ref revision); } }
    volatile bool ready;
    public bool Ready { get { return ready; } }
    public SasayakiCatalogWatch(string root, string derived) : this(root, derived, null) { }
    public SasayakiCatalogWatch(string root, string derived, string data) {
        Task.Run(() => {
            try {
                Attach(root, false);
                Attach(derived, true);
                if (!String.IsNullOrEmpty(data)) Attach(data, false, true);
            } catch { Interlocked.Increment(ref revision); }
            finally { Interlocked.Increment(ref revision); ready = true; }
        });
    }
    void Attach(string path, bool derived, bool sandbox = false) {
        if (!Directory.Exists(path)) return;
        var watcher = new FileSystemWatcher(path) {
            IncludeSubdirectories = true,
            NotifyFilter = NotifyFilters.FileName | NotifyFilters.DirectoryName | NotifyFilters.LastWrite | NotifyFilters.Size,
            InternalBufferSize = 32768
        };
        FileSystemEventHandler changed = (sender, args) => {
            string relative = (args.Name ?? "").Replace('\\', '/');
            string name = relative.Split('/')[0];
            if (sandbox) {
                // Data also contains progress, logs and job state. Those writes
                // must not invalidate the library or provoke refresh loops.
                if (name == "yt_ingest" || name == "cien_ingest" || name == "twitcasting_ingest" ||
                    name == "openrec_ingest" || name == "fanbox_ingest" || name == "mellowfan_ingest" ||
                    relative == "sandbox_remote/catalog.json") Interlocked.Increment(ref revision);
                return;
            }
            if (derived || (name.Length != 0 && !name.StartsWith("_") && !name.StartsWith(".") &&
                name != "Sasayaki" && name != "the owner 2" && name != "models" && name != "covers" && name != "fonts"))
                Interlocked.Increment(ref revision);
        };
        watcher.Created += changed; watcher.Deleted += changed; watcher.Changed += changed;
        watcher.Renamed += (sender, args) => {
            changed(sender, args);
            changed(sender, new FileSystemEventArgs(WatcherChangeTypes.Renamed, path, args.OldName ?? ""));
        };
        watcher.Error += (sender, args) => Interlocked.Increment(ref revision);
        lock (gate) {
            if (disposed) { watcher.Dispose(); return; }
            watchers.Add(watcher);
        }
        watcher.EnableRaisingEvents = true;
    }
    public void Dispose() {
        lock (gate) {
            disposed = true;
            foreach (var watcher in watchers) watcher.Dispose();
            watchers.Clear();
        }
    }
}
