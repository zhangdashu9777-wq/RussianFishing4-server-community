using System;
using System.Linq;
using System.Net;
using System.Windows.Forms;
using System.IO;
using System.Web.Script.Serialization;
public class InteropCheck {
 [STAThread] public static int Main(string[] args){
  ServicePointManager.SecurityProtocol=SecurityProtocolType.Tls12;
  var c=new AdminClient(args[0]);var records=c.Call<PlayerInfo[]>("/admin/accounts?q=qa");if(records.Length!=1)throw new Exception("account search");
  var uri="/admin/player?id="+records[0].ID;var p=c.Call<Player>(uri);if(p.Level!=40 || p.GoldCents!=200000 || p.SilverCents!=100000000 || p.Skills.Any(x=>x!=100))throw new Exception("defaults");
  p.Skills[3]=114.5;
  var body=new {p.ID,p.Revision,Level=39,SilverCents=12345,GoldCents=111,p.Skills};var saved=c.Call<Player>(uri,body);
  if(saved.Skills[3]!=114.5 || saved.Level!=39 || saved.SilverCents!=12345 || saved.GoldCents!=111 || c.Call<Player>(uri).Revision!=saved.Revision)throw new Exception("save");
  bool conflict=false;try{c.Call<Player>(uri,body);}catch(Exception e){conflict=e.Message.Contains("重新读取");}if(!conflict)throw new Exception("write conflict");
  var plate=c.Call<Plate>("/admin/weekly?date=2026-11-24");if(plate.Week!="2026-W48" || plate.Rows.Length!=252 || !plate.Rows.Any(r=>r.Matches("蚯蚓")))throw new Exception("weekly");
  // Exercise the same form and event handlers used by operators, without displaying it.
  using(var form=new Manager()){
    var info=typeof(Manager);var hidden=System.Reflection.BindingFlags.Instance|System.Reflection.BindingFlags.NonPublic;
    info.GetMethod("ShowPlayer",hidden).Invoke(form,new object[]{saved});
    info.GetField("client",hidden).SetValue(form,c);
    info.GetField("plate",hidden).SetValue(form,plate);
    info.GetMethod("ApplyFilter",hidden).Invoke(form,null);
    var grid=(DataGridView)info.GetField("baits",hidden).GetValue(form);if(grid.Rows.Count!=252)throw new Exception("grid");
    ((TextBox)info.GetField("filter",hidden).GetValue(form)).Text="蚯蚓";if(grid.Rows.Count==0 || grid.Rows.Count>=252)throw new Exception("filter");
  }
  var codec=new JavaScriptSerializer();var pair=codec.Deserialize<Pair>(File.ReadAllText(args[0]));pair.Fingerprint=new string('0',64);File.WriteAllText(args[1],codec.Serialize(pair));
  bool pin=false;try{new AdminClient(args[1]).Call<PlayerInfo[]>("/admin/accounts");}catch{pin=true;}if(!pin)throw new Exception("TLS pin");
  Console.WriteLine("PASS account lookup, write, conflict, weekly query, desktop form, text filter, TLS pin");return 0;
 }
}
