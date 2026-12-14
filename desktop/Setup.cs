using System;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.IO.Compression;
using System.Reflection;
using System.Threading;
using System.Threading.Tasks;
using System.Windows.Forms;
using Microsoft.Win32;

class Setup : Form {
    static readonly string root=Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData),"PaxomCore");
    static readonly string app=Path.Combine(root,"App"), data=Path.Combine(root,"Data");
    static readonly string executable=Path.Combine(app,"PaxomCore.exe");
    static readonly string[] links={
        Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.DesktopDirectory),"PaxomCore.lnk"),
        Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.Programs),"PaxomCore.lnk")
    };
    const string Key=@"Software\Microsoft\Windows\CurrentVersion\Uninstall\PaxomCore";
    readonly Button install = new Button(), choose = new Button();
    readonly Label status = new Label();
    readonly CheckBox shortcut = new CheckBox();
    readonly ProgressBar bar = new ProgressBar();
    string database;
    bool busy, done;
    readonly bool unattended;
    internal int Result=5;
    static Stream Resource(string name) { return Assembly.GetExecutingAssembly().GetManifestResourceStream(name); }

    [STAThread] static int Main(string[] args) {
        Application.EnableVisualStyles();
        if(args.Length==1 && args[0]=="--verify") {
            var output=Path.Combine(Environment.CurrentDirectory,"verify");
            if(Directory.Exists(output)) return 2;
            Extract(output,null);
            return 0;
        }
        if(args.Length==1 && args[0]=="--preview") {
            using(var form=new Setup()) using(var image=new Bitmap(form.Width,form.Height)) {
                form.ShowInTaskbar=false;
                form.StartPosition=FormStartPosition.Manual;
                form.Location=new Point(-30000,-30000);
                form.Show();
                Application.DoEvents();
                form.DrawToBitmap(image,new Rectangle(Point.Empty,form.Size));
                image.Save("setup.png",System.Drawing.Imaging.ImageFormat.Png);
            }
            return 0;
        }
        bool upgradeExisting=args.Length==1 && args[0]=="--upgrade-existing";
        bool first;
        using(var mutex=new Mutex(true,@"Local\PaxomCore.Setup",out first)) {
            if(!first) { if(!upgradeExisting) MessageBox.Show("Установщик уже запущен."); return 1; }
            if(upgradeExisting) {
                if(!File.Exists(executable) || !File.Exists(Path.Combine(root,"Setup.exe")) || !Directory.Exists(data)) return 2;
                if(Process.GetProcessesByName("PaxomCore").Length>0) return 3;
                try {
                    Version old;
                    if(!Version.TryParse(FileVersionInfo.GetVersionInfo(executable).FileVersion,out old) ||
                       old>=new Version(Application.ProductVersion+".0")) return 4;
                    using(var upgrade=new Setup(true,true)) {
                        Application.Run(upgrade);
                        return upgrade.Result;
                    }
                } catch { return 5; }
            }
            if(args.Length==1 && args[0]=="--remove") { Remove(); return 0; }
            bool update=false;
            int pid;
            Guid nonce;
            if(args.Length>0 && args[0]=="--update") {
                if(args.Length!=3 || !int.TryParse(args[1],out pid) || pid<=0 ||
                    !Guid.TryParseExact(args[2],"N",out nonce) || !File.Exists(executable)) return 2;
                try {
                    using(var host=Process.GetProcessById(pid))
                    using(var ready=EventWaitHandle.OpenExisting(@"Local\PaxomCore.Update."+nonce.ToString("N"))) {
                        if(!String.Equals(host.MainModule.FileName,executable,StringComparison.OrdinalIgnoreCase)) return 2;
                        ready.Set();
                        if(!host.WaitForExit(35000)) { MessageBox.Show("Закройте PaxomCore и повторите обновление."); return 1; }
                        update=true;
                    }
                } catch(ArgumentException) { return 2; }
                catch(InvalidOperationException) { return 2; }
                catch(WaitHandleCannotBeOpenedException) { return 2; }
                catch(System.ComponentModel.Win32Exception) { return 2; }
            }
            Application.Run(new Setup(update));
        }
        return 0;
    }
    static void Extract(string to,IProgress<int> progress) {
        using(var zip=new ZipArchive(Resource("payload"))) {
            int i=0;
            foreach(var file in zip.Entries) {
                string path=Installation.SafePath(to,file.FullName);
                Directory.CreateDirectory(Path.GetDirectoryName(path));
                using(var output=new FileStream(path,FileMode.CreateNew))
                using(var input=file.Open()) input.CopyTo(output);
                if(progress!=null && ++i%40==0) progress.Report(i*93/zip.Entries.Count);
            }
        }
    }
    static void Remove() {
        if(MessageBox.Show("Удалить приложение? База и настройки останутся в "+data,"PaxomCore",MessageBoxButtons.YesNo)!=DialogResult.Yes) return;
        try {
            if(Process.GetProcessesByName("PaxomCore").Length>0) throw new Exception("Сначала закройте PaxomCore.");
            using(var zip=new ZipArchive(Resource("payload")))
                foreach(var file in zip.Entries) File.Delete(Installation.SafePath(app,file.FullName));
            foreach(string link in links) if(Owned(link)) File.Delete(link);
            Registry.CurrentUser.DeleteSubKey(Key,false);
            MessageBox.Show("Приложение удалено. Данные сохранены.");
        } catch(Exception e) { MessageBox.Show(e.Message,"PaxomCore"); }
    }
    static dynamic Link(string path) {
        dynamic shell=Activator.CreateInstance(Type.GetTypeFromProgID("WScript.Shell"));
        return shell.CreateShortcut(path);
    }
    static bool Owned(string path) {
        return File.Exists(path) && String.Equals(Link(path).TargetPath,executable,StringComparison.OrdinalIgnoreCase);
    }
    static readonly Color ink=Color.FromArgb(19,44,50);
    static readonly Color accent=Color.FromArgb(0,108,104);
    void Configure(Button button,string label,int left,int top,int width,bool primary) {
        button.SetBounds(left,top,width,41);
        button.Text=label;
        button.BackColor=primary?accent:Color.White;
        button.ForeColor=primary?Color.White:ink;
        button.FlatStyle=FlatStyle.Flat;
        button.FlatAppearance.BorderColor=primary?accent:Color.FromArgb(206,219,219);
        button.Cursor=Cursors.Hand;
        Controls.Add(button);
    }

    Setup(bool update=false,bool quiet=false) {
        unattended=quiet;
        Text="PaxomCore";
        Icon=Icon.ExtractAssociatedIcon(Application.ExecutablePath);
        BackColor=Color.FromArgb(243,246,246); ForeColor=ink;
        Font=new Font("Segoe UI",10); ClientSize=new Size(640,395);
        FormBorderStyle=FormBorderStyle.FixedSingle;
        MaximizeBox=false; StartPosition=FormStartPosition.CenterScreen;
        var mark=new PictureBox { Image=Icon.ToBitmap(), SizeMode=PictureBoxSizeMode.CenterImage };
        mark.SetBounds(32,28,43,43); Controls.Add(mark);
        var brand=new Label {Text="PaxomCore", Font=new Font("Segoe UI",18,FontStyle.Bold)};
        brand.SetBounds(86,30,265,43); Controls.Add(brand);
        var version=new Label {Text="Версия "+Application.ProductVersion, TextAlign=ContentAlignment.MiddleRight};
        version.SetBounds(386,31,222,38); Controls.Add(version);
        var title=new Label {Text=File.Exists(executable)?"Обновление приложения":"Установка приложения",
            Font=new Font("Segoe UI Semibold",19)};
        title.SetBounds(28,98,580,46); Controls.Add(title);
        status.SetBounds(31,150,575,55); status.ForeColor=Color.FromArgb(56,84,88);
        status.Text=File.Exists(executable)?"База, настройки и профиль останутся на месте.\r\n%LOCALAPPDATA%\\PaxomCore\\Data":
            "Только для вашей учётной записи Windows\r\n%LOCALAPPDATA%\\PaxomCore\\App";
        Controls.Add(status);
        Configure(choose,"Перенести базу из файла…",32,211,258,false);
        choose.Visible=!File.Exists(Path.Combine(data,"leads.db"));
        choose.Click+=(s,e)=>{
            using(var picker=new OpenFileDialog{Filter="SQLite|*.db;*.sqlite;*.sqlite3",FileName="leads.db"}) {
                if(picker.ShowDialog()==DialogResult.OK) { database=picker.FileName; status.Text="Будет создана копия базы:\r\n"+database; }
            }
        };
        shortcut.SetBounds(32,264,570,33);
        shortcut.Checked=!File.Exists(executable) || Owned(links[0]);
        shortcut.Text="Ярлык на рабочем столе"; Controls.Add(shortcut);
        bar.SetBounds(32,305,576,5); Controls.Add(bar);
        Configure(install,File.Exists(executable)?"Обновить":"Установить",410,326,198,true);
        install.Click+=Go;
        FormClosing+=(s,e)=>e.Cancel=busy;
        if(unattended) {
            ShowInTaskbar=false; Opacity=0;
            StartPosition=FormStartPosition.Manual;
            Location=new Point(-30000,-30000);
        }
        if(update) Shown+=(s,e)=>Go(s,e);
    }

    void Register() {
        string setup=Path.Combine(root,"Setup.exe");
        foreach(string path in links) {
            if(path==links[0] && !shortcut.Checked) continue;
            if(File.Exists(path)) continue; // Existing owned shortcuts already target the stable executable path.
            dynamic l=Link(path);
            l.TargetPath=executable; l.WorkingDirectory=app; l.IconLocation=executable+",0"; l.Save();
        }
        using(var key=Registry.CurrentUser.CreateSubKey(Key)) {
            key.SetValue("DisplayName","PaxomCore"); key.SetValue("DisplayIcon",executable);
            key.SetValue("UninstallString","\""+setup+"\" --remove");
            key.SetValue("DisplayVersion",Application.ProductVersion);
        }
    }
    async void Go(object sender,EventArgs e) {
        if(done) { Process.Start(executable); Close(); return; }
        busy=true; choose.Enabled=install.Enabled=shortcut.Enabled=false;
        bool exclusive;
        using(var gate=new Mutex(true,@"Local\PaxomCore.Desktop",out exclusive)) {
        string staging=Path.Combine(root,"install-"+Guid.NewGuid().ToString("N"));
        try {
            if(!exclusive || Process.GetProcessesByName("PaxomCore").Length>0) throw new Exception("Перед обновлением закройте PaxomCore.");
            if(File.Exists(executable) && new Version(FileVersionInfo.GetVersionInfo(executable).FileVersion)>new Version(Application.ProductVersion+".0"))
                throw new Exception("Уже установлена более новая версия PaxomCore.");
            if(Directory.Exists(app) && Directory.GetFiles(app).Length>0 && !File.Exists(executable))
                throw new Exception("Папка приложения уже занята: "+app);
            status.Text="Установка приложения…";
            Directory.CreateDirectory(data);
            var progress=new Progress<int>(v=>bar.Value=v);
            await Task.Run(()=>Extract(staging,progress));
            using(var probe=Process.Start(new ProcessStartInfo(Path.Combine(staging,"PaxomCore.exe"),"--runtime"){
                UseShellExecute=false,WorkingDirectory=staging
            })) {
                if(!await Task.Run(()=>probe.WaitForExit(25000))) throw new TimeoutException();
                if(probe.ExitCode!=0) {
                    if(!unattended && MessageBox.Show("Требуется Microsoft Edge WebView2. Открыть страницу загрузки Microsoft?",
                        "PaxomCore",MessageBoxButtons.YesNo)==DialogResult.Yes)
                        Process.Start("https://developer.microsoft.com/microsoft-edge/webview2/");
                    return;
                }
            }
            using(var python=Process.Start(new ProcessStartInfo(Path.Combine(staging,"python.exe"),
                "-B -c \"from lead_hunter import desktop,web\"") {
                WorkingDirectory=staging,UseShellExecute=false,CreateNoWindow=true
            })) {
                if(!await Task.Run(()=>python.WaitForExit(30000))) throw new TimeoutException();
                if(python.ExitCode!=0) throw new Exception("Проверка локального модуля не пройдена.");
            }
            if(database!=null) {
                var info=new ProcessStartInfo(Path.Combine(staging,"python.exe"),"-B -m lead_hunter.desktop --import \""+database+"\""){
                    WorkingDirectory=data,UseShellExecute=false,CreateNoWindow=true
                };
                using(var p=Process.Start(info)) {
                    await Task.Run(()=>p.WaitForExit());
                    if(p.ExitCode!=0) throw new Exception("Не удалось импортировать базу. Проверьте файл и наличие базы в Data.");
                }
                database=null;
            }
            Installation.Switch(root,staging,Application.ExecutablePath,Register);
            done=true; Result=0; status.Text="Готово. Ваши данные хранятся отдельно:\r\n"+data;
            bar.Value=100; install.Text="Открыть PaxomCore"; choose.Visible=false;
        } catch(Exception ex) {
            if(!unattended) MessageBox.Show(ex.Message,"PaxomCore",MessageBoxButtons.OK,MessageBoxIcon.Warning);
            status.Text="Установка не завершена.";
            choose.Enabled=shortcut.Enabled=true;
        } finally {
            busy=false; install.Enabled=true;
            try { if(Directory.Exists(staging)) Directory.Delete(staging,true); }
            catch(IOException) {} catch(UnauthorizedAccessException) {}
            if(unattended) Close();
        }
        }
    }
}
