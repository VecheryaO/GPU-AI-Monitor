using System;
using System.IO;
using System.IO.Compression;
using System.Reflection;
using System.Security.Cryptography;
using System.Threading;
using System.Diagnostics;
using System.Linq;
using System.Text;
using System.Windows.Forms;

[assembly:AssemblyVersion("@APP_VERSION@.0")]
[assembly:AssemblyFileVersion("@APP_VERSION@.0")]
[assembly:AssemblyProduct("GPU Monitor AI")]
[assembly:AssemblyInformationalVersion("@APP_RELEASE@")]
[assembly:AssemblyTitle("GPU Monitor AI")]
class Bootstrap {
    static string Quote(string value){
        var text=new StringBuilder("\"");int slashes=0;
        foreach(char c in value){
            if(c=='\\'){slashes++;continue;}
            if(c=='\"'){text.Append('\\',slashes*2+1);text.Append(c);}
            else{text.Append('\\',slashes);text.Append(c);}slashes=0;
        }
        text.Append('\\',slashes*2);text.Append('"');return text.ToString();
    }
    [STAThread]static void Main(string[] args){
        Application.EnableVisualStyles();
        try{
            using(var mutex=new Mutex(false,"Local\\AI-GPU-Monitor-Extract")){
                bool locked=false;
                try{try{locked=mutex.WaitOne(60000);}catch(AbandonedMutexException){locked=true;}
                    if(!locked)throw new Exception("Распаковка уже выполняется. Повторите запуск через минуту.");
                    string hash;
                    using(var stream=Assembly.GetExecutingAssembly().GetManifestResourceStream("GPU.Monitor.Payload"))
                    using(var sha=SHA256.Create())hash=BitConverter.ToString(sha.ComputeHash(stream)).Replace("-","").ToLowerInvariant();
                    string home=Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData),"AI GPU Monitor");
                    string apps=Path.Combine(home,"App");Directory.CreateDirectory(apps);
                    string folder=Path.Combine(apps,"@APP_SERIES@-"+hash.Substring(0,16));
                    if(!File.Exists(Path.Combine(folder,"ready"))||!File.Exists(Path.Combine(folder,"desktop","GPU-Monitor.exe"))||!File.Exists(Path.Combine(folder,"runtime","pythonw.exe"))){
                        string staging=Path.Combine(apps,"unpack-"+Guid.NewGuid().ToString("N"));Directory.CreateDirectory(staging);
                        using(var stream=Assembly.GetExecutingAssembly().GetManifestResourceStream("GPU.Monitor.Payload"))
                        using(var archive=new ZipArchive(stream,ZipArchiveMode.Read)){
                            foreach(var entry in archive.Entries){
                                string relative=entry.FullName.Replace('/',Path.DirectorySeparatorChar);
                                string prefix="GPU-Monitor-AI-@APP_SERIES@"+Path.DirectorySeparatorChar;
                                if(!relative.StartsWith(prefix,StringComparison.Ordinal))throw new Exception("Некорректный комплект приложения.");
                                relative=relative.Substring(prefix.Length);
                                string target=Path.GetFullPath(Path.Combine(staging,relative));
                                if(!target.StartsWith(staging+Path.DirectorySeparatorChar,StringComparison.OrdinalIgnoreCase))throw new Exception("Некорректный путь в комплекте.");
                                if(String.IsNullOrEmpty(entry.Name)){Directory.CreateDirectory(target);continue;}
                                Directory.CreateDirectory(Path.GetDirectoryName(target));entry.ExtractToFile(target);
                            }
                        }
                        File.WriteAllText(Path.Combine(staging,"ready"),hash);
                        if(Directory.Exists(folder))folder=folder+"-"+Guid.NewGuid().ToString("N").Substring(0,8);
                        Directory.Move(staging,folder);
                    }
                    var launch=new ProcessStartInfo(Path.Combine(folder,"desktop","GPU-Monitor.exe"),String.Join(" ",args.Select(Quote))){UseShellExecute=false,WorkingDirectory=folder};
                    launch.EnvironmentVariables["GPU_MONITOR_LAUNCHER"]=Application.ExecutablePath;
                    using(var child=Process.Start(launch)){}
                }finally{if(locked)mutex.ReleaseMutex();}
            }
        }catch(Exception e){MessageBox.Show("Не удалось запустить GPU Monitor AI\n\n"+e.Message,"GPU Monitor AI",MessageBoxButtons.OK,MessageBoxIcon.Error);Environment.ExitCode=1;}
    }
}
