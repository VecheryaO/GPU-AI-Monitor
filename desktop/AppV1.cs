using System;
using System.IO;
using System.Drawing;
using System.Diagnostics;
using System.Net;
using System.Threading;
using System.Threading.Tasks;
using System.Runtime.InteropServices;
using System.Windows.Forms;
using System.Collections.Generic;
using System.Web.Script.Serialization;
using Microsoft.Win32;
using Microsoft.Web.WebView2.Core;
using Microsoft.Web.WebView2.WinForms;

[assembly:System.Reflection.AssemblyVersion("@APP_VERSION@.0")]
[assembly:System.Reflection.AssemblyFileVersion("@APP_VERSION@.0")]
[assembly:System.Reflection.AssemblyProduct("GPU Monitor AI")]
[assembly:System.Reflection.AssemblyInformationalVersion("@APP_RELEASE@")]
[assembly:System.Reflection.AssemblyTitle("GPU Monitor AI")]
class GpuWindow : Form {
    static void Log(string text){try{File.AppendAllText(Path.Combine(AppDomain.CurrentDomain.BaseDirectory,"launch.log"),DateTime.Now.ToString("s")+" "+text+Environment.NewLine);}catch{}}
    readonly WebView2 view=new WebView2();
    readonly Label message=new Label();
    readonly NotifyIcon tray=new NotifyIcon();
    readonly System.Windows.Forms.Timer poll=new System.Windows.Forms.Timer();
    readonly System.Windows.Forms.Timer retryTimer=new System.Windows.Forms.Timer();
    readonly Button retryButton=new Button();
    bool initializing=false;
    int retries=0;
    readonly JavaScriptSerializer json=new JavaScriptSerializer(){MaxJsonLength=16777216};
    readonly string root=Directory.GetParent(AppDomain.CurrentDomain.BaseDirectory.TrimEnd(Path.DirectorySeparatorChar)).FullName;
    readonly string profileRoot=Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData),"AI GPU Monitor");
    readonly string[] args;
    readonly bool smoke;
    readonly int port;
    string dataDir;
    bool quitting=false,polling=false;
    long eventCursor=-1;
    bool notifications=true,quiet=false;
    Dictionary<string,object> prefs=new Dictionary<string,object>();
    [DllImport("dwmapi.dll")] static extern int DwmSetWindowAttribute(IntPtr hwnd,int attribute,ref int value,int size);
    [DllImport("user32.dll")] static extern bool SetForegroundWindow(IntPtr hwnd);
    [DllImport("user32.dll")] static extern IntPtr FindWindow(string cls,string title);
    [DllImport("user32.dll")] static extern bool ShowWindow(IntPtr hwnd,int cmd);
    [DllImport("shcore.dll")] static extern int SetProcessDpiAwareness(int awareness);
    string Url { get { return "http://127.0.0.1:"+port; } }
    string Option(string name,string fallback) { for(int i=0;i<args.Length-1;i++)if(args[i]==name)return args[i+1];return fallback; }
    public GpuWindow(string[] arguments) {
        Log("Create window");
        args=arguments; smoke=Array.IndexOf(args,"--smoke")>=0;port=int.Parse(Option("--port","8790"));
        dataDir=Option("--data-dir",Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.UserProfile),".gpu-monitor","Data"));
        Directory.CreateDirectory(profileRoot);
        try { prefs=json.Deserialize<Dictionary<string,object>>(File.ReadAllText(Path.Combine(profileRoot,"window.json"))); } catch { }
        Text="GPU Monitor AI @APP_LABEL@"; Size=new Size(1320,900); MinimumSize=new Size(660,540);
        AutoScaleMode=AutoScaleMode.Dpi; StartPosition=FormStartPosition.CenterScreen;
        BackColor=Color.FromArgb(32,32,32); Font=new Font("Segoe UI",10); Icon=Icon.ExtractAssociatedIcon(Application.ExecutablePath);
        if(!smoke) {
            try { var rect=new Rectangle(Convert.ToInt32(prefs["x"]),Convert.ToInt32(prefs["y"]),Convert.ToInt32(prefs["width"]),Convert.ToInt32(prefs["height"]));
                if(rect.Width>=660&&rect.Height>=540&&Array.Exists(Screen.AllScreens,s=>s.WorkingArea.IntersectsWith(rect))){StartPosition=FormStartPosition.Manual;Bounds=rect;}
                TopMost=prefs.ContainsKey("alwaysOnTop")&&Convert.ToBoolean(prefs["alwaysOnTop"]);
            } catch { }
        }
        message.Text="Подключение к вашей ИИ-станции…"; message.ForeColor=Color.White;
        message.TextAlign=ContentAlignment.MiddleCenter; message.Dock=DockStyle.Fill;
        view.Dock=DockStyle.Fill;view.DefaultBackgroundColor=BackColor;
        Controls.Add(view);Controls.Add(message);
        retryButton.Text="Повторить подключение";retryButton.Dock=DockStyle.Bottom;retryButton.Height=44;
        retryButton.Visible=false;Controls.Add(retryButton);
        retryButton.Click+=async(s,e)=>{retries=0;await Initialize();};
        retryTimer.Interval=3000;retryTimer.Tick+=async(s,e)=>{retryTimer.Stop();await Initialize();};
        var menu=new ContextMenuStrip();
        menu.Items.Add("Открыть GPU Monitor AI",null,(s,e)=>RestoreWindow());
        menu.Items.Add("Поверх других окон",null,(s,e)=>{TopMost=!TopMost;SavePrefs();SendNativeSettings();});
        menu.Items.Add(new ToolStripSeparator());
        menu.Items.Add("Закрыть окно и оставить сбор данных",null,(s,e)=>{quitting=true;Close();});
        menu.Items.Add("Завершить монитор",null,async(s,e)=>{try{await Request("/api/shutdown",true);}catch{}quitting=true;Close();});
        tray.Icon=Icon;tray.Text="GPU Monitor AI @APP_LABEL@";tray.ContextMenuStrip=menu;tray.Visible=!smoke;
        tray.DoubleClick+=(s,e)=>RestoreWindow();tray.BalloonTipClicked+=(s,e)=>RestoreWindow();
        poll.Interval=5000;poll.Tick+=async(s,e)=>await Poll();
        Shown+=async(s,e)=>await Initialize();
        FormClosing+=(s,e)=>{SavePrefs();if(!quitting&&!smoke&&e.CloseReason==CloseReason.UserClosing){e.Cancel=true;Hide();}};
        FormClosed+=(s,e)=>{Log("Form closed");poll.Stop();retryTimer.Stop();retryTimer.Dispose();tray.Visible=false;tray.Dispose();};
    }
    void RestoreWindow(){Show();WindowState=FormWindowState.Normal;Activate();SetForegroundWindow(Handle);}
    void SavePrefs(){
        if(smoke)return;Rectangle r=WindowState==FormWindowState.Normal?Bounds:RestoreBounds;
        prefs["x"]=r.X;prefs["y"]=r.Y;prefs["width"]=r.Width;prefs["height"]=r.Height;prefs["alwaysOnTop"]=TopMost;
        try{File.WriteAllText(Path.Combine(profileRoot,"window.json"),json.Serialize(prefs));}catch{}
    }
    protected override void OnHandleCreated(EventArgs e){base.OnHandleCreated(e);int dark=1,corners=2,backdrop=2;DwmSetWindowAttribute(Handle,20,ref dark,4);DwmSetWindowAttribute(Handle,33,ref corners,4);DwmSetWindowAttribute(Handle,38,ref backdrop,4);}
    async Task<string> Request(string path,bool post=false){
        var req=(HttpWebRequest)WebRequest.Create(Url+path);req.Proxy=null;
        if(post){req.Method="POST";req.ContentLength=0;req.Headers["X-GPU-Monitor"]="1";}
        var task=req.GetResponseAsync();var done=await Task.WhenAny(task,Task.Delay(3000));
        if(done!=task){req.Abort();throw new TimeoutException();}
        using(var response=await task)using(var reader=new StreamReader(response.GetResponseStream()))return await reader.ReadToEndAsync();
    }
    async Task<bool> Available(bool upgrade=false){
        try{var d=json.Deserialize<Dictionary<string,object>>(await Request("/api/status"));
            if(!d.ContainsKey("app_id")||Convert.ToString(d["app_id"])!="ai.gpu-monitor")throw new InvalidOperationException("На порту "+port+" работает прежний или другой сервер. Завершите прежний GPU Monitor AI перед обновлением.");
            if((Array.IndexOf(args,"--data-dir")<0||(smoke&&Array.IndexOf(args,"--smoke-migrate")>=0))&&!File.Exists(Path.Combine(dataDir,"monitor.sqlite3"))){
                // HTTP backup reads the running collector's actual Windows context.
                using(var client=new WebClient()){
                    client.Proxy=null;byte[] bytes=await client.DownloadDataTaskAsync(Url+"/api/backup");
                    Directory.CreateDirectory(dataDir);
                    using(var archive=new System.IO.Compression.ZipArchive(new MemoryStream(bytes),System.IO.Compression.ZipArchiveMode.Read)){
                        var database=archive.GetEntry("monitor.sqlite3");if(database==null)throw new IOException("В резервной копии нет истории.");
                        foreach(var entry in archive.Entries){
                            string name=entry.FullName;
                            if(Path.GetFileName(name)!=name||name.Contains("..")||!(name=="settings.json"||name=="daily-energy.json"||(name.StartsWith("energy-")&&name.EndsWith(".json"))))continue;
                            string path=Path.Combine(dataDir,name);if(!File.Exists(path))using(var input=entry.Open())using(var output=File.Create(path))input.CopyTo(output);
                        }
                        string temp=Path.Combine(dataDir,"migration-"+Guid.NewGuid().ToString("N")+".tmp");
                        using(var input=database.Open())using(var output=File.Create(temp))input.CopyTo(output);
                        File.Move(temp,Path.Combine(dataDir,"monitor.sqlite3"));
                    }
                }
            }
            string reported=Convert.ToString(d["version"]);
            string channel=d.ContainsKey("channel")?Convert.ToString(d["channel"]):"";
            if(reported!="@APP_VERSION@"||channel!="@APP_CHANNEL@"){
                Version oldVersion,targetVersion=new Version("@APP_VERSION@");
                if(!Version.TryParse(reported,out oldVersion))throw new InvalidOperationException("Неизвестная версия сборщика: "+reported);
                bool canUpgrade=oldVersion<targetVersion;
                int previousRc,targetRc;string targetChannel="@APP_CHANNEL@";
                if(oldVersion==targetVersion&&channel.StartsWith("rc.")&&Int32.TryParse(channel.Substring(3),out previousRc))
                    canUpgrade=targetChannel==""||(targetChannel.StartsWith("rc.")&&Int32.TryParse(targetChannel.Substring(3),out targetRc)&&targetRc>previousRc);
                if(!canUpgrade||!upgrade)
                    throw new InvalidOperationException("Сборщик версии "+reported+" "+channel+" несовместим с окном @APP_VERSION@ @APP_CHANNEL@. Откройте соответствующую версию приложения.");
                message.Text="Обновление сборщика GPU Monitor AI…\r\nИстория сохраняется. Генерации продолжают работать.";
                await Request("/api/shutdown",true);
                var deadline=DateTime.UtcNow.AddSeconds(15);
                while(DateTime.UtcNow<deadline){
                    await Task.Delay(250);
                    try{
                        var current=json.Deserialize<Dictionary<string,object>>(await Request("/api/status"));
                        if(Convert.ToString(current["app_id"])!="ai.gpu-monitor")throw new InvalidOperationException("Порт занят другим приложением.");
                        if(Convert.ToString(current["version"])=="@APP_VERSION@"&&Convert.ToString(current.ContainsKey("channel")?current["channel"]:"")=="@APP_CHANNEL@")return true;
                    }catch(WebException ex){if(ex.Status==WebExceptionStatus.ConnectFailure)return false;throw;}
                    catch(TimeoutException){}
                }
                throw new TimeoutException("Сборщик сохраняет данные и завершает работу. Повторяем подключение автоматически.");
            }
            return true;
        }catch(WebException ex){if(ex.Status==WebExceptionStatus.ConnectFailure)return false;throw;}
    }
    async Task Initialize(){
        if(initializing||IsDisposed)return;initializing=true;retryTimer.Stop();retryButton.Visible=false;
        Log("Initialize");
        try{
            message.Show();message.Text="Подключение к вашей ИИ-станции…";
            bool available=false;
            for(int attempt=0;attempt<5;attempt++){
                try{available=await Available(true);break;}
                catch(TimeoutException){if(attempt==4)throw;}
                catch(WebException ex){if(ex.Status!=WebExceptionStatus.Timeout||attempt==4)throw;}
                await Task.Delay(500);
            }
            if(!available){
                string script=Path.Combine(root,"service.py"),python=Path.Combine(root,"runtime","pythonw.exe");
                if(!File.Exists(script))throw new FileNotFoundException("Не найден service.py. Распакуйте весь комплект приложения.");
                if(!File.Exists(python))throw new FileNotFoundException("Не найден встроенный Python. Распакуйте папку runtime рядом с desktop.");
                var info=new ProcessStartInfo(python,"\""+script+"\" --port "+port+" --data-dir \""+dataDir+"\""){WorkingDirectory=root,UseShellExecute=false,CreateNoWindow=true};
                using(var process=Process.Start(info)){}
                bool ready=false;for(int i=0;i<30;i++){
                    await Task.Delay(400);
                    try{if(await Available()){ready=true;break;}}
                    catch(TimeoutException){}
                    catch(WebException ex){if(ex.Status!=WebExceptionStatus.Timeout)throw;}
                }
                if(!ready)throw new Exception("Сборщик не ответил. Проверьте monitor.log в каталоге данных и доступность порта "+port+".");
            }
            Log("Create WebView2 environment");
            var gpuSettings=json.Deserialize<Dictionary<string,object>>(await Request("/api/settings"));
            bool powerSaving=gpuSettings.ContainsKey("monitor_gpu")&&Convert.ToString(gpuSettings["monitor_gpu"])=="power_saving";
            bool highPerformance=gpuSettings.ContainsKey("monitor_gpu")&&Convert.ToString(gpuSettings["monitor_gpu"])=="high_performance";
            var options=new CoreWebView2EnvironmentOptions();
            if(powerSaving)options.AdditionalBrowserArguments="--force_low_power_gpu";
            if(highPerformance)options.AdditionalBrowserArguments="--force_high_performance_gpu";
            var env=await CoreWebView2Environment.CreateAsync(null,Path.Combine(profileRoot,(smoke?"WebView2-QA-":"WebView2-")+(powerSaving?"power-saving":highPerformance?"high-performance":"system")),options);
            await view.EnsureCoreWebView2Async(env);
            var browser=view.CoreWebView2;
            browser.Settings.AreDevToolsEnabled=false;browser.Settings.IsStatusBarEnabled=false;
            browser.Settings.AreDefaultContextMenusEnabled=false;browser.Settings.IsPasswordAutosaveEnabled=false;browser.Settings.IsGeneralAutofillEnabled=false;
            browser.NavigationStarting+=(s,e)=>{Uri uri;if(!Uri.TryCreate(e.Uri,UriKind.Absolute,out uri)||uri.Scheme!="http"||uri.Host!="127.0.0.1"||uri.Port!=port)e.Cancel=true;};
            browser.NewWindowRequested+=(s,e)=>{e.Handled=true;Uri uri;if(Uri.TryCreate(e.Uri,UriKind.Absolute,out uri)&&uri.Scheme=="https")Process.Start(new ProcessStartInfo(e.Uri){UseShellExecute=true});};
            browser.DownloadStarting+=(s,e)=>{var deferral=e.GetDeferral();e.Handled=true;BeginInvoke(new Action(()=>{try{using(var dlg=new SaveFileDialog()){dlg.FileName=Path.GetFileName(e.ResultFilePath);dlg.Filter="Все файлы|*.*";if(dlg.ShowDialog(this)==DialogResult.OK)e.ResultFilePath=dlg.FileName;else e.Cancel=true;}}finally{deferral.Complete();}}));};
            browser.WebMessageReceived+=(s,e)=>HandleMessage(e.WebMessageAsJson);
            browser.NavigationCompleted+=async(s,e)=>{
                if(!e.IsSuccess){message.Text="Не удалось загрузить панель. Проверьте соединение со сборщиком.";message.Show();return;}
                message.Hide();SendNativeSettings();
                try{File.Delete(Path.Combine(profileRoot,"desktop-error.txt"));}catch{}
                if(smoke)await Smoke();else{poll.Start();await Poll();}
            };
            retries=0;Log("Navigate "+Url);browser.Navigate(Url+"/");
        }catch(Exception ex){
            message.Text="Не удалось открыть GPU Monitor AI\r\n\r\n"+ex.Message;
            File.WriteAllText(Path.Combine(profileRoot,"desktop-error.txt"),ex.ToString());
            if(smoke){Environment.ExitCode=1;quitting=true;Close();}
            else{retryButton.Visible=true;retryButton.BringToFront();if(retries++<3)retryTimer.Start();}
        }
        finally{initializing=false;}
    }
    bool Autostart(){using(var key=Registry.CurrentUser.OpenSubKey(@"Software\Microsoft\Windows\CurrentVersion\Run"))return key!=null&&key.GetValue("AI GPU Monitor")!=null;}
    void SendNativeSettings(){if(view.CoreWebView2!=null)view.CoreWebView2.PostWebMessageAsJson(json.Serialize(new{type="nativeSettings",autostart=Autostart(),alwaysOnTop=TopMost}));}
    void HandleMessage(string text){
        try{
            var m=json.Deserialize<Dictionary<string,object>>(text);string type=Convert.ToString(m["type"]);
            if(type=="getNativeSettings")SendNativeSettings();
            if(type=="graphicsSettings")Process.Start(new ProcessStartInfo("ms-settings:display-advancedgraphics"){UseShellExecute=true});
            if(type=="displaySettings")Process.Start(new ProcessStartInfo("ms-settings:display"){UseShellExecute=true});
            if(type=="copyAppPath"&&m.ContainsKey("value")&&Convert.ToString(m["value"]).Length<4096)Clipboard.SetText(Convert.ToString(m["value"]));
            if(type=="restartWindow"){
                var start=new ProcessStartInfo(Application.ExecutablePath,"--wait-ui-exit --port "+port+" --data-dir \""+dataDir+"\""){UseShellExecute=false,WorkingDirectory=root};
                using(var child=Process.Start(start)){}
                quitting=true;Close();return;
            }
            if(type=="theme"){int dark=Convert.ToBoolean(m["dark"])?1:0;DwmSetWindowAttribute(Handle,20,ref dark,4);BackColor=dark==1?Color.FromArgb(32,32,32):Color.FromArgb(243,243,243);view.DefaultBackgroundColor=BackColor;}
            if(type=="alwaysOnTop"){TopMost=Convert.ToBoolean(m["value"]);SavePrefs();}
            if(type=="autostart")using(var key=Registry.CurrentUser.CreateSubKey(@"Software\Microsoft\Windows\CurrentVersion\Run")){
                string launcher=Environment.GetEnvironmentVariable("GPU_MONITOR_LAUNCHER");
                if(String.IsNullOrEmpty(launcher)||!File.Exists(launcher))launcher=Application.ExecutablePath;
                if(Convert.ToBoolean(m["value"]))key.SetValue("AI GPU Monitor","\""+launcher+"\" --background");else key.DeleteValue("AI GPU Monitor",false);
            }
            if(type=="status"){
                string load=m.ContainsKey("load")&&m["load"]!=null?Convert.ToString(m["load"])+"%":"—";
                string temp=m.ContainsKey("temperature")&&m["temperature"]!=null?Convert.ToString(m["temperature"])+"°C":"—";
                tray.Text="GPU Monitor AI · "+load+" · "+temp;
            }
        }catch(Exception ex){message.Text=ex.Message;SendNativeSettings();}
    }
    async Task Poll(){
        if(polling)return;polling=true;
        try{
            var cfg=json.Deserialize<Dictionary<string,object>>(await Request("/api/settings"));notifications=Convert.ToBoolean(cfg["notifications"]);quiet=Convert.ToBoolean(cfg["quiet"]);
            var data=json.Deserialize<Dictionary<string,object>>(await Request("/api/status"));
            object[] events=data.ContainsKey("events")?(object[])data["events"]:new object[0];
            long newest=eventCursor;var fresh=new List<string>();
            foreach(var obj in events){var e=(Dictionary<string,object>)obj;long id=Convert.ToInt64(e["id"]);newest=Math.Max(newest,id);if(eventCursor>=0&&id>eventCursor)fresh.Add(Convert.ToString(e["message"]));}
            if(eventCursor>=0&&fresh.Count>0&&notifications&&!quiet){tray.BalloonTipTitle="GPU Monitor AI";tray.BalloonTipText=fresh.Count==1?fresh[0]:fresh.Count+" новых событий. "+fresh[0];tray.BalloonTipIcon=ToolTipIcon.Info;tray.ShowBalloonTip(5000);}
            eventCursor=newest<0?0:newest;
            var gs=data.ContainsKey("gpus")?(object[])data["gpus"]:new object[0];
            if(gs.Length>0){var g=(Dictionary<string,object>)gs[0];tray.Text="GPU Monitor AI · "+Convert.ToString(g["load"])+"% · "+Convert.ToString(g["temperature"])+"°C";}
        }catch{}finally{polling=false;}
    }
    async Task Smoke(){
        await Task.Delay(7000);string folder=Option("--snapshot-dir",AppDomain.CurrentDomain.BaseDirectory);Directory.CreateDirectory(folder);
        var results=new Dictionary<string,object>();
        foreach(string page in new[]{"overview","windows","history","energy","events","sessions","settings"}){
            await view.CoreWebView2.ExecuteScriptAsync("document.querySelector('[data-page=\""+page+"\"]').click()");await Task.Delay(1400);
            results[page]=await view.CoreWebView2.ExecuteScriptAsync("JSON.stringify({title:document.title,body:document.body.innerText,overflow:document.documentElement.scrollWidth>innerWidth,theme:document.documentElement.dataset.theme,queueVisible:!!document.querySelector('#queue')&&document.querySelector('#queue').getBoundingClientRect().bottom<innerHeight})");
            if(page=="overview"){
                results["firstRun"]=await view.CoreWebView2.ExecuteScriptAsync("(()=>{const b=document.getElementById('setupPorts'),t=document.getElementById('setupTariff');if(!b||!t||!b.offsetWidth||!t.offsetWidth)return 'configured';b.click();let ports=document.activeElement.name;nav('overview');t.click();let tariff=document.activeElement.name;let valid=document.getElementById('settingsForm').checkValidity();nav('overview');window.scrollTo(0,0);return {ports,tariff,valid};})()");
                await Task.Delay(350);
            }
            if(page=="windows"){
                results["windowRenderer"]=await view.CoreWebView2.ExecuteScriptAsync("rendererName()");
                string before=await Request("/api/settings");
                results["gpuDraft"]=await view.CoreWebView2.ExecuteScriptAsync("(()=>{let next=document.querySelector('#gpuApps input[name=monitor-gpu]:not(:checked):not(:disabled)');if(next)next.click();return JSON.stringify({applyEnabled:!document.getElementById('applyIgpu').disabled,draft:monitorDraft,saved:monitorSaved});})()");
                if(before!=await Request("/api/settings"))throw new IOException("Переключатель изменил настройки до Применить");
                await view.CoreWebView2.ExecuteScriptAsync("monitorDraft=monitorSaved;gpuDraft.clear();restoreGpuDraft=false;renderGpuChoices()");
            }
            using(var file=File.Create(Path.Combine(folder,page+".png")))await view.CoreWebView2.CapturePreviewAsync(CoreWebView2CapturePreviewImageFormat.Png,file);
            if(page=="windows"){
                results["overlayControl"]=await view.CoreWebView2.ExecuteScriptAsync("JSON.stringify({button:!!document.getElementById('closeOverlay'),status:document.getElementById('overlayStatus').innerText})");
            }
            if(page=="history"){
                string clicked=await view.CoreWebView2.ExecuteScriptAsync("(()=>{let j=jobRows.find(j=>j.key.startsWith('bionic:')&&j.status==='completed'&&j.executor!=='local_3d');if(!j)return false;detail(j);let b=document.getElementById('restartJob');if(!b)return false;b.click();return true;})()");
                if(clicked=="true"){
                    await Task.Delay(1400);
                    results["restartJobConfirm"]=await view.CoreWebView2.ExecuteScriptAsync("JSON.stringify({open:document.getElementById('executorDialog').open,text:document.getElementById('executorDialog').innerText})");
                    using(var file=File.Create(Path.Combine(folder,"restart-job-confirm.png")))await view.CoreWebView2.CapturePreviewAsync(CoreWebView2CapturePreviewImageFormat.Png,file);
                    await view.CoreWebView2.ExecuteScriptAsync("document.getElementById('executorDialog').close();document.getElementById('jobDialog').close()");
                }
            }
            if(page=="overview"){
                foreach(string control in new[]{"force","restart"}){
                    string selector=control=="force"?"[data-force]":"[data-restart]";
                    string clicked=await view.CoreWebView2.ExecuteScriptAsync("(()=>{let b=document.querySelector('"+selector+"');if(!b)return false;b.click();return true;})()");
                    if(clicked!="true")continue;
                    await Task.Delay(1200);
                    results[control+"Confirm"]=await view.CoreWebView2.ExecuteScriptAsync("JSON.stringify({open:document.getElementById('executorDialog').open,text:document.getElementById('executorDialog').innerText})");
                    using(var file=File.Create(Path.Combine(folder,control+"-confirm.png")))await view.CoreWebView2.CapturePreviewAsync(CoreWebView2CapturePreviewImageFormat.Png,file);
                    await view.CoreWebView2.ExecuteScriptAsync("document.getElementById('executorDialog').close()");
                }
            }
        }
        File.WriteAllText(Path.Combine(folder,"smoke-result.json"),json.Serialize(results));Log("Smoke complete");BeginInvoke(new Action(()=>{quitting=true;Close();}));
    }
    [STAThread]static void Main(string[] args){
        Log("Start");AppDomain.CurrentDomain.UnhandledException+=(s,e)=>Log("Unhandled: "+e.ExceptionObject);Application.ThreadException+=(s,e)=>Log("UI exception: "+e.Exception);
        SetProcessDpiAwareness(2);Application.EnableVisualStyles();Application.SetCompatibleTextRenderingDefault(false);
        bool smoke=Array.IndexOf(args,"--smoke")>=0;string suffix=smoke?"QA":"Main";
        using(var mutex=new Mutex(false,"Local\\AI-GPU-Monitor-"+suffix)){
            if(!mutex.WaitOne(Array.IndexOf(args,"--wait-ui-exit")>=0?15000:0,false)){IntPtr hwnd=FindWindow(null,"GPU Monitor AI @APP_LABEL@");if(hwnd!=IntPtr.Zero){ShowWindow(hwnd,9);SetForegroundWindow(hwnd);}else MessageBox.Show("GPU Monitor AI уже запущен. Для обновления выберите в трее «Завершить монитор» и запустите GPU Monitor AI @APP_LABEL@ повторно.","Обновление GPU Monitor AI");return;}
            try{var window=new GpuWindow(args);if(Array.IndexOf(args,"--background")>=0)window.Shown+=(s,e)=>window.Hide();Application.Run(window);Log("Message loop completed");}finally{mutex.ReleaseMutex();}
        }
    }
}
