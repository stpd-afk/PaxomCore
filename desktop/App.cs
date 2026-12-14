using System;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.Net;
using System.Web.Script.Serialization;
using System.Runtime.InteropServices;
using System.Threading;
using System.Threading.Tasks;
using System.Windows.Forms;
using Microsoft.Web.WebView2.Core;
using Microsoft.Web.WebView2.WinForms;

class App : Form {
    const string Origin = "http://127.0.0.1:48139/";
    readonly string root = AppDomain.CurrentDomain.BaseDirectory;
    readonly WebView2 view = new WebView2 { Dock=DockStyle.Fill, DefaultBackgroundColor=Color.FromArgb(243,246,246) };
    readonly bool check;
    readonly string data;
    Process server;
    bool closing;
    [DllImport("dwmapi.dll")]
    static extern int DwmSetWindowAttribute(IntPtr window, int attribute, ref int value, int size);
    [DllImport("user32.dll")] static extern bool SetProcessDPIAware();

    [STAThread] static int Main(string[] args) {
        SetProcessDPIAware();
        if(args.Length==1 && args[0]=="--runtime") {
            try { return String.IsNullOrEmpty(CoreWebView2Environment.GetAvailableBrowserVersionString()) ? 1 : 0; }
            catch { return 1; }
        }
        Application.EnableVisualStyles();
        bool first;
        using(var single = new Mutex(true, @"Local\PaxomCore.Desktop", out first)) {
            if (!first) { MessageBox.Show("PaxomCore уже запущен."); return 1; }
            using(var window = new App(args.Length == 1 && args[0] == "--check")) Application.Run(window);
        }
        return Environment.ExitCode;
    }

    App(bool test) {
        check = test;
        data = check ? Path.Combine(root,"check-data") :
            Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData),"PaxomCore","Data");
        Text = "PaxomCore";
        Icon = Icon.ExtractAssociatedIcon(Application.ExecutablePath);
        BackColor=Color.FromArgb(243,246,246);
        StartPosition=FormStartPosition.CenterScreen;
        Size = new Size(1320,900);
        MinimumSize = new Size(760,580);
        Controls.Add(view);
        Shown += Start;
    }

    static void External(string url) {
        Uri uri;
        if(!Uri.TryCreate(url,UriKind.Absolute,out uri) || !String.IsNullOrEmpty(uri.UserInfo)) return;
        switch(uri.Scheme) {
            case "https": case "http": case "tel": case "mailto":
            case "tg": case "viber": case "max": case "whatsapp":
                try { Process.Start(new ProcessStartInfo(uri.AbsoluteUri) { UseShellExecute=true }); }
                catch { MessageBox.Show("Не удалось открыть ссылку. Проверьте приложение по умолчанию."); }
                break;
        }
    }

    async void Start(object sender,EventArgs args) {
        try {
            int dark=0;
            DwmSetWindowAttribute(Handle,20,ref dark,4);
            Directory.CreateDirectory(data);
            string config=Path.Combine(data,"config.yaml");
            if(!File.Exists(config)) File.Copy(Path.Combine(root,"config.yaml"),config);
            var info = new ProcessStartInfo(Path.Combine(root,"python.exe"),"-B -u -m lead_hunter.desktop") {
                WorkingDirectory=data, CreateNoWindow=true, UseShellExecute=false,
                RedirectStandardInput=true, RedirectStandardOutput=true, RedirectStandardError=true
            };
            server=Process.Start(info);
            server.ErrorDataReceived += (s,e) => {
                if(e.Data!=null && !e.Data.StartsWith("127.0.0.1")) {
                    try { File.AppendAllText(Path.Combine(data,"startup.log"),e.Data+Environment.NewLine); }
                    catch(IOException) {}
                }
            };
            server.BeginErrorReadLine();
            var ready=server.StandardOutput.ReadLineAsync();
            if(await Task.WhenAny(ready,Task.Delay(25000))!=ready || ready.Result==null || !ready.Result.StartsWith("READY "))
                throw new Exception("Локальный модуль не запустился. Проверьте порт 48139 и журнал " + data);
            string session=ready.Result.Substring(6);
            if(closing) return;
            var env = await CoreWebView2Environment.CreateAsync(null,Path.Combine(data,"Browser"));
            await view.EnsureCoreWebView2Async(env);
            var core = view.CoreWebView2;
            core.AddWebResourceRequestedFilter(Origin+"*",CoreWebView2WebResourceContext.All);
            core.WebResourceRequested += (s,e) => {
                if(e.Request.Uri.StartsWith(Origin,StringComparison.Ordinal))
                    e.Request.Headers.SetHeader("X-Paxom-Session",session);
            };
            core.Settings.AreDefaultContextMenusEnabled = false;
            core.Settings.IsStatusBarEnabled = false;
            core.Settings.AreDevToolsEnabled = false;
            core.NewWindowRequested += (s,e) => { e.Handled=true; if(e.IsUserInitiated) External(e.Uri); };
            core.NavigationStarting += (s,e) => {
                if(!e.Uri.StartsWith(Origin,StringComparison.Ordinal)) {
                    e.Cancel=true; if(e.IsUserInitiated) External(e.Uri);
                }
            };
            core.WebMessageReceived += Updates;
            core.NavigationCompleted += async (s,e)=>{
                if(!closing && e.IsSuccess && core.Source==Origin) {
                    try { await view.ExecuteScriptAsync(Channel.TextResource("updates.js")); }
                    catch(Exception ex) { if(!closing) Fail(ex); }
                }
            };
            if(check) core.NavigationCompleted += Verify;
            view.Source = new Uri(Origin);
        } catch(Exception ex) { Fail(ex); }
    }
    Channel channel;
    Release available;
    bool busy, autoChecked;
    string updateStatus="";

    void UpdateStatus(string message) {
        updateStatus=message;
        if(closing || view.CoreWebView2==null || view.CoreWebView2.Source!=Origin) return;
        view.CoreWebView2.PostWebMessageAsJson(new JavaScriptSerializer().Serialize(new {
            type="desktop-update",busy=busy,version=available==null?null:available.version,message=message
        }));
    }

    async void Updates(object sender,CoreWebView2WebMessageReceivedEventArgs e) {
        if(closing || e.Source!=Origin || view.CoreWebView2.Source!=Origin) return;
        string action;
        try { action=e.TryGetWebMessageAsString(); } catch(ArgumentException) { return; }
        if(action=="paxom:ready" && (busy || autoChecked || check)) {
            UpdateStatus(check?"Проверка интерфейса":updateStatus); return;
        }
        if(busy || check) return;
        if(action=="paxom:install" && available!=null) {
            var release=available;
            if(MessageBox.Show(this,"Закрыть PaxomCore и установить версию "+release.version+
                "?\r\nТекущие поиски остановятся. База и настройки сохранятся.",
                "Обновление PaxomCore",MessageBoxButtons.YesNo,MessageBoxIcon.Question,
                MessageBoxDefaultButton.Button2)!=DialogResult.Yes) return;
            busy=true;
            UpdateStatus("Скачивание и проверка…");
            string path=Path.Combine(Path.GetTempPath(),"PaxomCore-"+Guid.NewGuid().ToString("N")+".exe");
            try {
                int pid=Process.GetCurrentProcess().Id;
                await Task.Run(()=>channel.Fetch(release,path,Channel.ReadRemote,file=>{
                    if(closing) throw new OperationCanceledException();
                    string nonce=Guid.NewGuid().ToString("N");
                    using(var ready=new EventWaitHandle(false,EventResetMode.AutoReset,@"Local\PaxomCore.Update."+nonce))
                    using(var started=Process.Start(new ProcessStartInfo(file,"--update "+pid+" "+nonce) {UseShellExecute=false})) {
                        if(started==null || !ready.WaitOne(15000)) throw new IOException("Установщик не ответил.");
                    }
                }));
                busy=false;
                Close();
            } catch(Exception ex) {
                busy=false;
                available=null;
                UpdateStatus(ex is InvalidDataException ? ex.Message : "Не удалось запустить обновление. Повторите проверку.");
            }
            return;
        }
        if(action!="paxom:ready" && action!="paxom:check") return;
        busy=true;
        autoChecked=true;
        string status;
        try {
            channel=Channel.Load();
            UpdateStatus("Версия "+channel.version+" · Проверка…");
            available=await Task.Run(()=>channel.Latest(Channel.ReadRemote));
            status=available==null ? "Установлена последняя версия "+channel.version :
                "Версия "+channel.version+" · Доступно обновление";
        } catch(WebException error) {
            var response=error.Response as HttpWebResponse;
            status=response!=null && response.StatusCode==HttpStatusCode.NotFound ?
                "Канал обновлений ещё не опубликован." : "GitHub недоступен. Повторите позже.";
            if(response!=null) response.Dispose();
        } catch(Exception error) {
            status=error is InvalidDataException?error.Message:"Не удалось проверить обновление.";
        }
        busy=false;
        UpdateStatus(status);
    }

    async void Verify(object sender,CoreWebView2NavigationCompletedEventArgs args) {
        try {
            for(int i=0;i<80;i++) {
                if(await view.ExecuteScriptAsync("!!(document.querySelector('#toggle-search') && document.body.dataset.ready==='true' && document.querySelector('#desktop-update[data-bound]'))")=="true") {
                    using(var output=File.Create(Path.Combine(data,"native.png")))
                        await view.CoreWebView2.CapturePreviewAsync(CoreWebView2CapturePreviewImageFormat.Png,output);
                    Close(); return;
                }
                await Task.Delay(150);
            }
            string info=await view.ExecuteScriptAsync("JSON.stringify({ready:document.body.dataset.ready,button:!!document.querySelector('#toggle-search'),updates:!!document.querySelector('#desktop-update[data-bound]')})");
            throw new Exception("Не загрузился интерфейс: "+info);
        } catch(Exception ex) { Fail(ex); }
    }
    void Fail(Exception ex) {
        if(closing) return;
        Environment.ExitCode=1;
        if(check) File.WriteAllText(Path.Combine(root,"check-error.txt"),ex.ToString());
        else MessageBox.Show(ex.Message,"PaxomCore",MessageBoxButtons.OK,MessageBoxIcon.Error);
        Close();
    }
    protected override void OnFormClosed(FormClosedEventArgs e) {
        closing=true;
        view.Dispose();
        if(server!=null) {
            if(!server.HasExited) { server.StandardInput.Close(); server.WaitForExit(20000); }
            server.Dispose();
        }
        base.OnFormClosed(e);
    }
}
