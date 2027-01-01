// Offline process for inspecting the real CLI/ConPTY argument and environment boundary.
using System;
using System.IO;
using System.Text;
using System.Diagnostics;
using System.Text.RegularExpressions;
using System.Web.Script.Serialization;

class AgentProbe
{
    static void Main(string[] args)
    {
        var trace = Environment.GetEnvironmentVariable("E2E_AGENT_TRACE");
        if (!String.IsNullOrEmpty(trace))
            File.AppendAllText(trace, "started\n");
        Console.OutputEncoding = new UTF8Encoding(false);
        if (args.Length > 0 && args[0] == "-p")
        {
            string prompt = Console.In.ReadToEnd();
            if (prompt.Contains("case-fail"))
                Environment.Exit(7);
            Console.WriteLine(prompt.Contains("case-empty") ? "NO_LESSON" :
                new JavaScriptSerializer().Serialize(new { title = "offline case", redlines = "retain evidence" }));
            return;
        }
        var record = new {
            cwd = Directory.GetCurrentDirectory(),
            output = Environment.GetEnvironmentVariable("SPECHUB_VERIFY_OUTPUT_DIR"),
            data = Environment.GetEnvironmentVariable("SPECHUB_DATA_DIR"),
            args = args,
        };
        if (Environment.GetEnvironmentVariable("SPECHUB_SESSION_ID") == null)
        {
            Console.WriteLine(new JavaScriptSerializer().Serialize(record));
            return;
        }
        Console.WriteLine("Offline Agent | " + Path.GetFileName(record.cwd));
        if (args.Length >= 2 && (args[0] == "--resume" || args[0] == "--session-id"))
            Console.WriteLine("Binding " + args[0] + " " + args[1]);
        var sid = Environment.GetEnvironmentVariable("SPECHUB_SESSION_ID");
        var prefix = Path.Combine(record.data, sid);
        // Consumers read the record as soon as the final path exists.
        File.WriteAllText(prefix + ".probe.tmp", new JavaScriptSerializer().Serialize(new {
            record.cwd, record.data, record.args, plugin = Environment.GetEnvironmentVariable("PROBE_PLUGIN")
        }));
        File.Move(prefix + ".probe.tmp", prefix + ".probe");
        if (File.Exists(Path.Combine(record.data, "phase-ready")) && args.Length >= 2)
        {
            using (var client = new System.Net.WebClient())
            {
                client.Proxy = null;
                client.Headers["Content-Type"] = "application/json";
                client.UploadString(Environment.GetEnvironmentVariable("SPECHUB_HOOK_URL"),
                    new JavaScriptSerializer().Serialize(new { hook_event_name = "SessionStart", session_id = args[1] }));
            }
        }
        string line;
        while ((line = Console.ReadLine()) != null)
        {
            File.AppendAllText(prefix + ".inputs", line + "\n");
            if (File.Exists(Path.Combine(record.data, "allow-implementation")) && line.Contains("P1")
                && Array.IndexOf(args, "--append-system-prompt") < 0 && args[0] == "--session-id")
                File.WriteAllText(Path.Combine(record.cwd, "implementation.txt"), sid);
            if (record.output != null && line.Contains("ui-smoke.md") && line.Contains("report.md")
                && File.Exists(Path.Combine(record.data, "verify-chain")))
            {
                var location = Path.GetFullPath(record.output);
                var expected = Path.Combine(record.cwd, "outputs", "verify");
                if (Path.GetDirectoryName(location) != expected || !line.Contains(location))
                    Environment.Exit(8);
                var source = Path.Combine(record.cwd, "verify", "ui-smoke.md");
                var text = File.ReadAllText(source);
                if (!text.Contains("Alpha UI")) Environment.Exit(9);
                File.WriteAllText(Path.Combine(location, "report.md"), "# Pass\n" + sid + "\n" + text);
            }
            string bin = AppDomain.CurrentDomain.BaseDirectory;
            string helper = Path.Combine(bin, "publication_probe.py");
            var marker = Regex.Match(String.Join(" ", args), @"\[ARCHIVE_READY ([a-f0-9]{32}) ");
            string permit = Path.Combine(record.data, "authorize-build");
            if (!String.IsNullOrWhiteSpace(line) && marker.Success && File.Exists(helper) && File.Exists(permit))
            {
                File.Move(permit, prefix + ".building");
                string tag = File.ReadAllText(prefix + ".building") == "push" ? "-" : "v1.0.0";
                var start = new ProcessStartInfo(File.ReadAllText(Path.Combine(bin, "python-path")),
                    "-I \"" + helper + "\" " + marker.Groups[1].Value + " " + tag);
                start.UseShellExecute = false;
                start.CreateNoWindow = true;
                using (var child = Process.Start(start))
                {
                    child.WaitForExit();
                    if (child.ExitCode != 0) Environment.Exit(child.ExitCode);
                }
            }
            Console.WriteLine("Input received");
        }
    }
}
