"""Publication figures drawn only from the audited experiment data."""
import json
from pathlib import Path
import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
import numpy as np

ROOT=Path(__file__).resolve().parent
DATA=ROOT/'data'
OUT=ROOT/'figures';OUT.mkdir(exist_ok=True)
baseline=json.loads((DATA/'baseline.json').read_text())
count=json.loads((DATA/'count_audit.json').read_text())
plt.rcParams.update({'font.family':'DejaVu Serif','font.size':12,'axes.labelsize':12,
                     'axes.titlesize':13,'legend.fontsize':11,'axes.spines.top':False,
                     'axes.spines.right':False,'savefig.dpi':240})
COLORS=('#d0d0d0','#505050')


def finish(fig,name,handles,labels):
    fig.legend(handles,labels,loc='lower center',bbox_to_anchor=(.5,.005),ncol=2,frameon=False)
    fig.tight_layout(rect=(0,.10,1,1),w_pad=2.0)
    fig.savefig(OUT/(name+'.png'),facecolor='white',bbox_inches='tight')
    fig.savefig(OUT/(name+'.svg'),facecolor='white',bbox_inches='tight')
    plt.close(fig)


def bars(ax,x,left,right,limit=None):
    a=ax.bar(x-.18,left,width=.34,color=COLORS[0],edgecolor='black',linewidth=.65,hatch='///')
    b=ax.bar(x+.18,right,width=.34,color=COLORS[1],edgecolor='black',linewidth=.65)
    for group in (a,b):
        for p in group:
            h=p.get_height()
            ax.annotate(f'{h:g}',(p.get_x()+p.get_width()/2,h),xytext=(0,4),
                        textcoords='offset points',ha='center',va='bottom',fontsize=11)
    ax.set_xticks(x,[str(int(n)) for n in x]);ax.set_xlabel('Повтор')
    ax.grid(axis='y',alpha=.25);ax.set_axisbelow(True)
    if limit is not None:
        ax.axhline(limit,ls='--',lw=1,color='black')
        ax.text(.98,.96,f'Квота {limit:g}',ha='right',va='top',
                transform=ax.transAxes,fontsize=10)
    return a,b


def scenario_figure():
    fig,axes=plt.subplots(1,2,figsize=(8.4,4.0))
    x=np.arange(1,4,dtype=float)
    disk={m:[next(c['allocated_disk_gib'] for c in baseline['cases'] if c['case']=='disk' and c['mode']==m and c['repetition']==i)
             for i in (1,2,3)] for m in ('count_only','protected')}
    count_values={m:[next(c['objects'] for c in count['cases'] if c['mode']==m and c['repetition']==i)
                    for i in (1,2,3)] for m in ('racy_count','protected')}
    axes[0].set_ylim(0,71);handles=bars(axes[0],x,disk['count_only'],disk['protected'],40)
    axes[0].set_title('С1 Дисковый бюджет');axes[0].set_ylabel('Учтённый диск модели, ГиБ')
    axes[1].set_ylim(0,30);bars(axes[1],x,count_values['racy_count'],count_values['protected'],3)
    axes[1].set_title('С2 Количество объектов');axes[1].set_ylabel('Модельные объекты')
    finish(fig,'quota_scenarios',handles,['Без паттерна','С паттерном'])


if __name__=='__main__':
    scenario_figure()
    print(OUT)
