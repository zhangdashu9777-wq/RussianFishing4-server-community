using System;
using System.Collections.Generic;
using System.Drawing;
using System.IO;
using System.Linq;
using System.Net;
using System.Security.Cryptography;
using System.Text;
using System.Threading.Tasks;
using System.Web.Script.Serialization;
using System.Windows.Forms;

public class Pair { public string URL,Token,Fingerprint; }
public class PlayerInfo {
    public long ID {get;set;} public string Login {get;set;} public string Name {get;set;}
    public override string ToString(){return Name+"  ·  "+Login+"  ·  "+ID;}
}
public class Player : PlayerInfo { public int Level; public long XP,SilverCents,GoldCents;public double[] Skills;public string Revision; }
public class BaitRow {
    public string Fish,Name,Maps,Water,Baits,Flavours,Lures,Star;
    public bool Matches(string q){return String.Join(" ",new[]{Fish,Name,Maps,Water,Baits,Flavours,Lures,Star}).IndexOf(q,StringComparison.OrdinalIgnoreCase)>=0;}
}
public class Plate {public string Week,Start,End;public BaitRow[] Rows;}
public sealed class AdminClient {
    readonly Pair profile;
    public string Address { get{return profile.URL;} }
    public AdminClient(string file){
        if(new FileInfo(file).Length>8192)throw new Exception("连接文件过大。");
        profile=new JavaScriptSerializer().Deserialize<Pair>(File.ReadAllText(file,Encoding.UTF8));
        Uri uri;
        if(profile==null || !Uri.TryCreate(profile.URL,UriKind.Absolute,out uri) || uri.Scheme!="https" || uri.UserInfo!="" || uri.AbsolutePath!="/" || uri.Query!="" || uri.Fragment!="" || !Hex(profile.Fingerprint) || !Hex(profile.Token))throw new Exception("连接文件格式无效。");
    }
    static bool Hex(string s){return s!=null && s.Length==64 && s.All(Uri.IsHexDigit);}
    public T Call<T>(string path,object body=null){
        var codec=new JavaScriptSerializer();
        var request=(HttpWebRequest)WebRequest.Create(profile.URL.TrimEnd('/')+path);
        request.Proxy=null;request.AllowAutoRedirect=false;request.Timeout=12000;request.ReadWriteTimeout=12000;
        request.Headers["Authorization"]="Bearer "+profile.Token;
        request.ServerCertificateValidationCallback=(s,cert,chain,errors)=>{
            if(cert==null)return false;
            using(var sha=SHA256.Create()){
                string digest=BitConverter.ToString(sha.ComputeHash(cert.GetRawCertData())).Replace("-","");
                return String.Equals(digest,profile.Fingerprint,StringComparison.OrdinalIgnoreCase);
            }
        };
        try{
            if(body!=null){request.Method="PUT";request.ContentType="application/json";
                byte[] data=Encoding.UTF8.GetBytes(codec.Serialize(body));request.ContentLength=data.Length;
                using(var stream=request.GetRequestStream())stream.Write(data,0,data.Length);}
            using(var resp=request.GetResponse())using(var r=new StreamReader(resp.GetResponseStream(),Encoding.UTF8))
                return codec.Deserialize<T>(r.ReadToEnd());
        }catch(WebException ex){
            var resp=ex.Response as HttpWebResponse;
            if(resp!=null)using(resp)using(var r=new StreamReader(resp.GetResponseStream())){
                var error=codec.Deserialize<Dictionary<string,object>>(r.ReadToEnd());
                if(error!=null && error.ContainsKey("error"))throw new Exception(Convert.ToString(error["error"]));
            }
            throw new Exception("连接失败。请检查 Ubuntu 管理服务、IP、端口以及连接文件是否为本次启动生成。",ex);
        }
    }
}

public sealed class Manager : Form {
    AdminClient client;Player current;Plate plate;bool busy;
    readonly Label endpoint=new Label(),status=new Label(),details=new Label(),week=new Label();
    readonly Button import=new Button(),save=new Button();
    readonly TabControl tabs=new TabControl();
    readonly ComboBox players=new ComboBox();readonly TextBox search=new TextBox(),filter=new TextBox();
    readonly NumericUpDown level=Number(1,60,0),silver=Number(0,92233720368547758.07m,2),gold=Number(0,92233720368547758.07m,2);
    readonly DataGridView skills=Grid(),baits=Grid();readonly DateTimePicker date=new DateTimePicker();
    static readonly string[] labels={"浮子钓鱼","纺车钓法","水底钓鱼","捕获鱼饵","技术技能","烹调术","配置诱饵","制作拟饵","制作辅助用品","技能 10","海洋钓鱼"};
    public Manager(){
        Text="RF4 远程管理";Font=new Font("Microsoft YaHei UI",9);ClientSize=new Size(1060,720);MinimumSize=new Size(850,650);AutoScaleMode=AutoScaleMode.Dpi;StartPosition=FormStartPosition.CenterScreen;
        var layout=Stack();layout.RowStyles.Add(new RowStyle(SizeType.Absolute,52));layout.RowStyles.Add(new RowStyle(SizeType.Percent,100));layout.RowStyles.Add(new RowStyle(SizeType.Absolute,30));Controls.Add(layout);
        var connect=Bar();import.Text="导入连接文件";import.AutoSize=true;connect.Controls.Add(import);connect.Controls.Add(Labeled(endpoint,"尚未连接",650));layout.Controls.Add(connect,0,0);
        tabs.Dock=DockStyle.Fill;layout.Controls.Add(tabs,0,1);layout.Controls.Add(Labeled(status,"在 Ubuntu 启动 rf4-go-admin 后导入生成的 JSON。",1000),0,2);
        BuildAccount();BuildPlate();tabs.Enabled=false;
        import.Click+=async (s,e)=>{using(var d=new OpenFileDialog{Filter="RF4 管理连接 (*.json)|*.json"})if(d.ShowDialog()==DialogResult.OK)await Work(async()=>{
            ResetEditor();client=null;plate=null;baits.Rows.Clear();week.Text="";players.Items.Clear();endpoint.Text="尚未连接";
            var next=new AdminClient(d.FileName);var list=await Task.Run(()=>next.Call<PlayerInfo[]>("/admin/accounts"));client=next;endpoint.Text=next.Address;
            BindList(list);await LoadWeek(null);status.Text="已连接，可管理账号或按周查询饵盘。";});};
    }
    static TableLayoutPanel Stack(){var p=new TableLayoutPanel{Dock=DockStyle.Fill,ColumnCount=1,Padding=new Padding(8),AutoSize=false};p.ColumnStyles.Add(new ColumnStyle(SizeType.Percent,100));return p;}
    static FlowLayoutPanel Bar(){return new FlowLayoutPanel{Dock=DockStyle.Fill,WrapContents=false,AutoScroll=true,Padding=new Padding(2)};}
    static Label Labeled(Label l,string s,int w){l.Text=s;l.AutoEllipsis=true;l.Width=w;l.Height=28;l.TextAlign=ContentAlignment.MiddleLeft;return l;}
    static Label TextLabel(string s,int w){return Labeled(new Label(),s,w);}
    static NumericUpDown Number(decimal lo,decimal hi,int digits){return new NumericUpDown{Minimum=lo,Maximum=hi,DecimalPlaces=digits,ThousandsSeparator=true,Width=digits==0?68:156};}
    static DataGridView Grid(){return new DataGridView{Dock=DockStyle.Fill,AllowUserToAddRows=false,AllowUserToDeleteRows=false,ReadOnly=true,RowHeadersVisible=false,SelectionMode=DataGridViewSelectionMode.FullRowSelect,MultiSelect=false,BackgroundColor=Color.White,AutoSizeRowsMode=DataGridViewAutoSizeRowsMode.AllCells};}
    static Button ActionButton(string label,EventHandler action){var b=new Button{Text=label,AutoSize=true};b.Click+=action;return b;}
    void BuildAccount(){
        var tab=new TabPage("账号管理");tabs.TabPages.Add(tab);var p=Stack();tab.Controls.Add(p);
        foreach(int h in new[]{44,44,38,44})p.RowStyles.Add(new RowStyle(SizeType.Absolute,h));
        p.RowStyles.Add(new RowStyle(SizeType.Percent,100));p.RowStyles.Add(new RowStyle(SizeType.Absolute,46));
        var a=Bar();a.Controls.Add(TextLabel("昵称 / 登录名 / ID",119));search.Width=260;a.Controls.Add(search);
        var find=ActionButton("查询账号",async (s,e)=>await Work(async()=>{var q=search.Text.Trim();var list=await Task.Run(()=>client.Call<PlayerInfo[]>("/admin/accounts?q="+Uri.EscapeDataString(q)));BindList(list);status.Text="找到 "+list.Length+" 个账号，最多显示 100 个。";}));a.Controls.Add(find);search.KeyDown+=(s,e)=>{if(e.KeyCode==Keys.Enter){e.SuppressKeyPress=true;find.PerformClick();}};p.Controls.Add(a,0,0);
        var b=Bar();players.DropDownStyle=ComboBoxStyle.DropDownList;players.Width=420;b.Controls.Add(players);
        players.SelectedIndexChanged+=(s,e)=>ResetEditor();
        b.Controls.Add(ActionButton("读取账号",async (s,e)=>await Work(async()=>{var selected=players.SelectedItem as PlayerInfo;if(selected==null)throw new Exception("请选择账号。");ResetEditor();var row=await Task.Run(()=>client.Call<Player>("/admin/player?id="+selected.ID));ShowPlayer(row);status.Text="已读取账号。";})));p.Controls.Add(b,0,1);
        p.Controls.Add(Labeled(details,"",850),0,2);var values=Bar();
        foreach(var pair in new[]{new {label="等级",field=level},new {label="银币",field=silver},new {label="金币",field=gold}}){values.Controls.Add(TextLabel(pair.label,45));values.Controls.Add(pair.field);}p.Controls.Add(values,0,3);
        skills.Columns.Add("category","技能大类");skills.Columns.Add("progress","熟练度（%）");skills.Columns[0].ReadOnly=true;skills.Columns[0].Width=250;skills.Columns[1].AutoSizeMode=DataGridViewAutoSizeColumnMode.Fill;
        foreach(DataGridViewColumn c in skills.Columns)c.SortMode=DataGridViewColumnSortMode.NotSortable;
        skills.ReadOnly=false;skills.Columns[0].ReadOnly=true;skills.Columns[1].ReadOnly=false;p.Controls.Add(skills,0,4);
        save.Text="保存账号修改";save.AutoSize=true;save.Enabled=false;var actions=Bar();actions.Controls.Add(save);p.Controls.Add(actions,0,5);
        save.Click+=async (s,e)=>await Work(async()=>{
            if(current==null)return;skills.EndEdit();var pct=new double[11];
            for(int i=0;i<11;i++){if(!Double.TryParse(Convert.ToString(skills.Rows[i].Cells[1].Value),out pct[i])||Double.IsNaN(pct[i])||Double.IsInfinity(pct[i]))throw new Exception("请输入有效的熟练度："+labels[i]);}
            var target=current;var edit=new {ID=target.ID,Revision=target.Revision,Level=(int)level.Value,SilverCents=(long)(silver.Value*100),GoldCents=(long)(gold.Value*100),Skills=pct};
            string msg="保存账号 "+target.Name+"（"+target.ID+"）的修改？"+(edit.Level!=target.Level?"\r\n经验将调整为目标等级的起始经验。":"");
            if(MessageBox.Show(msg,"确认保存",MessageBoxButtons.OKCancel)!=DialogResult.OK)return;
            var updated=await Task.Run(()=>client.Call<Player>("/admin/player?id="+target.ID,edit));ShowPlayer(updated);status.Text="修改已写入 Ubuntu 账号库。";
        });ResetEditor();
    }
    void ResetEditor(){current=null;skills.Rows.Clear();details.Text="选中账号后点击“读取账号”。";level.Value=1;silver.Value=gold.Value=0;level.Enabled=silver.Enabled=gold.Enabled=skills.Enabled=save.Enabled=false;}
    void BindList(PlayerInfo[] list){players.Items.Clear();ResetEditor();players.Items.AddRange(list);if(list.Length>0)players.SelectedIndex=0;}
    void ShowPlayer(Player p){level.Maximum=Math.Max(60,p.Level);level.Value=p.Level;silver.Value=p.SilverCents/100m;gold.Value=p.GoldCents/100m;
        details.Text=p.Name+"   ·   ID "+p.ID+"   ·   总经验 "+p.XP.ToString("N0");skills.Rows.Clear();for(int i=0;i<11;i++)skills.Rows.Add((i+1)+"   "+labels[i],p.Skills[i]);
        current=p;level.Enabled=silver.Enabled=gold.Enabled=skills.Enabled=save.Enabled=true;}
    void BuildPlate(){
        var tab=new TabPage("每周饵盘");tabs.TabPages.Add(tab);var p=Stack();tab.Controls.Add(p);
        p.RowStyles.Add(new RowStyle(SizeType.Absolute,43));p.RowStyles.Add(new RowStyle(SizeType.Absolute,36));p.RowStyles.Add(new RowStyle(SizeType.Absolute,42));p.RowStyles.Add(new RowStyle(SizeType.Percent,100));
        var a=Bar();date.Format=DateTimePickerFormat.Custom;date.CustomFormat="yyyy-MM-dd";date.Width=130;a.Controls.Add(date);
        a.Controls.Add(ActionButton("查询该周",async(s,e)=>await Work(()=>LoadWeek(date.Value))));
        a.Controls.Add(ActionButton("上一周",async(s,e)=>await Work(()=>LoadWeek(date.Value.AddDays(-7)))));
        a.Controls.Add(ActionButton("下一周",async(s,e)=>await Work(()=>LoadWeek(date.Value.AddDays(7)))));
        a.Controls.Add(ActionButton("本周",async(s,e)=>await Work(()=>LoadWeek(null))));p.Controls.Add(a,0,0);
        p.Controls.Add(Labeled(week,"",820),0,1);
        var f=Bar();f.Controls.Add(TextLabel("筛选鱼种、地图或饵名",155));filter.Width=300;f.Controls.Add(filter);filter.TextChanged+=(s,e)=>ApplyFilter();p.Controls.Add(f,0,2);
        string[] names={"鱼种","地图","鱼饵","味型 / 颜色","拟饵系列","蹲星饵 / 物品 ID","水层","鱼种 ID"};int[] widths={110,180,165,120,220,180,100,110};
        for(int i=0;i<names.Length;i++){int n=baits.Columns.Add("col"+i,names[i]);baits.Columns[n].Width=widths[i];}
        baits.DefaultCellStyle.WrapMode=DataGridViewTriState.True;p.Controls.Add(baits,0,3);
    }
    async Task LoadWeek(DateTime? day){string url="/admin/weekly"+(day.HasValue?"?date="+day.Value.ToString("yyyy-MM-dd",System.Globalization.CultureInfo.InvariantCulture):"");
        var result=await Task.Run(()=>client.Call<Plate>(url));plate=result;date.Value=DateTime.ParseExact(result.Start,"yyyy-MM-dd",System.Globalization.CultureInfo.InvariantCulture);
        week.Text=result.Week+"   ·   北京时间 "+result.Start+" 00:00 至 "+result.End+" 00:00";ApplyFilter();}
    void ApplyFilter(){baits.Rows.Clear();if(plate==null)return;string q=filter.Text.Trim();foreach(var r in plate.Rows)if(r.Matches(q))baits.Rows.Add(r.Name,r.Maps,r.Baits,r.Flavours,r.Lures,r.Star,r.Water,r.Fish);status.Text="显示 "+baits.Rows.Count+" / "+plate.Rows.Length+" 个鱼种。";}
    async Task Work(Func<Task> op){if(busy)return;busy=true;import.Enabled=tabs.Enabled=false;UseWaitCursor=true;try{await op();}catch(Exception e){status.Text=e.Message;MessageBox.Show(this,e.Message,"RF4 管理",MessageBoxButtons.OK,MessageBoxIcon.Information);}finally{busy=false;UseWaitCursor=false;import.Enabled=true;tabs.Enabled=client!=null;}}
}
public static class App {
 [STAThread] public static void Main(){ServicePointManager.SecurityProtocol=SecurityProtocolType.Tls12;Application.EnableVisualStyles();Application.SetCompatibleTextRenderingDefault(false);Application.Run(new Manager());}
}
