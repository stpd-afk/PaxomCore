using System;
using System.Diagnostics;
using System.IO;

internal static class Installation {
    internal static string SafePath(string root,string relative) {
        if(String.IsNullOrWhiteSpace(relative) || Path.IsPathRooted(relative) || relative.Contains(":"))
            throw new InvalidDataException("Некорректный путь в установщике.");
        var start=Path.GetFullPath(root).TrimEnd(Path.DirectorySeparatorChar)+Path.DirectorySeparatorChar;
        var target=Path.GetFullPath(Path.Combine(root,relative));
        if(!target.StartsWith(start,StringComparison.OrdinalIgnoreCase) ||
           relative.Replace('\\','/').Split('/').Length>60 || relative.Contains(".."+"/") || relative.Contains(@"..\"))
            throw new InvalidDataException("Некорректный путь в установщике.");
        return target;
    }

    static void RejectLink(string path) {
        if((File.GetAttributes(path)&FileAttributes.ReparsePoint)!=0)
            throw new IOException("Не поддерживается путь через ссылку: "+path);
    }

    internal static void Switch(string root,string staged,string installer,Action register) {
        var app=Path.Combine(root,"App");
        var setup=Path.Combine(root,"Setup.exe");
        var backup=Path.Combine(root,"previous-"+Guid.NewGuid().ToString("N"));
        var previousApp=Path.Combine(backup,"App");
        var previousSetup=Path.Combine(backup,"Setup.exe");
        var incoming=staged+".exe";
        RejectLink(root);
        RejectLink(staged);
        if(!File.Exists(Path.Combine(staged,"PaxomCore.exe"))) throw new IOException("Неполный пакет.");
        if(Directory.Exists(app)) {
            RejectLink(app);
            if(!File.Exists(Path.Combine(app,"PaxomCore.exe")) && Directory.GetFileSystemEntries(app).Length>0)
                throw new IOException("Папка приложения уже занята.");
        }
        if(File.Exists(setup)) RejectLink(setup);
        bool replace=!String.Equals(Path.GetFullPath(installer),Path.GetFullPath(setup),StringComparison.OrdinalIgnoreCase);
        bool appMoved=false,setupMoved=false;
        try {
            if(replace) File.Copy(installer,incoming,false);
            if(Directory.Exists(app) || (replace && File.Exists(setup))) Directory.CreateDirectory(backup);
            if(Directory.Exists(app)) Directory.Move(app,previousApp);
            if(replace && File.Exists(setup)) File.Move(setup,previousSetup);
            Directory.Move(staged,app);
            appMoved=true;
            if(replace) {
                File.Move(incoming,setup);
                setupMoved=true;
            }
            register();
        } catch {
            // Restore both files even if registration failed after switching the binaries.
            try {
                if(appMoved) Directory.Move(app,staged);
                if(Directory.Exists(previousApp)) Directory.Move(previousApp,app);
            } finally {
                if(setupMoved) File.Move(setup,incoming);
                if(File.Exists(previousSetup)) File.Move(previousSetup,setup);
            }
            throw;
        } finally {
            try { if(File.Exists(incoming)) File.Delete(incoming); } catch(IOException) {}
        }
        // Recovery copy intentionally retained. Never recursively delete unknown files from an older app.
    }
}
